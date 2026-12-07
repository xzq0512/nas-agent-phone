"""Reverse WebSocket voice bridge client connecting feishu-grokbot-bridge to modem-daemon (/ws/voice-bridge).

Supports two-tier response handling for real GrokBot commands:
  1. Fast window (`fast_timeout_s`, default 12s): if GrokBot finishes quickly, reply is spoken live in the call.
  2. Deferred callback mode: if GrokBot needs longer (multi-step tools / Feishu / NAS ops), the live call
     politely hangs up first while this bridge keeps waiting in the background (up to 30 min). As soon as
     GrokBot calls `feishu_reply` / `feishu_send`, this bridge automatically triggers `/ivr/callback` on
     modem-daemon to call the owner back with ring-time preloaded TTS (<100ms instant voice on pickup).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import time
from typing import Any
from urllib.parse import urlsplit

log = logging.getLogger("grokbot-bridge.voice")

MODEM_WS_URL = os.environ.get("MODEM_WS_URL", "ws://modem-daemon:8765/ws/voice-bridge")
MODEM_TOKEN = os.environ.get("MODEM_TOKEN", "")
DEFAULT_FAST_TIMEOUT_S = float(os.environ.get("VOICE_FAST_TIMEOUT_S", "12.0"))
DEFERRED_TTL_S = float(os.environ.get("VOICE_DEFERRED_TTL_S", "1800.0"))


def _derive_modem_http_base() -> str:
    explicit = os.environ.get("MODEM_HTTP_URL", "").strip()
    if explicit:
        return explicit.rstrip("/")
    u = urlsplit(MODEM_WS_URL)
    scheme = "https" if u.scheme == "wss" else "http"
    return f"{scheme}://{u.netloc}"


MODEM_HTTP_BASE = _derive_modem_http_base()

_lock = threading.Lock()
_connected = False
# Active live-call slots waiting within fast_timeout_s
_pending: dict[str, dict[str, Any]] = {}
# Hung-up slots waiting in background for GrokBot completion -> auto callback
_deferred: dict[str, dict[str, Any]] = {}


def is_connected() -> bool:
    return _connected


def _extract_text(content: Any) -> str:
    if isinstance(content, dict):
        if "text" in content:
            return str(content["text"]).strip()
        return json.dumps(content, ensure_ascii=False)
    if isinstance(content, str):
        s = content.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                obj = json.loads(s)
                if isinstance(obj, dict) and "text" in obj:
                    return str(obj["text"]).strip()
            except Exception:
                pass
        return s
    return str(content or "").strip()


def _clean_for_voice(text: str) -> str:
    if not text:
        return ""
    s = re.sub(r"```[\s\S]*?```", " ", text)
    s = re.sub(r"`([^`]+)`", r"\1", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    s = re.sub(r"https?://\S+", "", s)
    s = re.sub(r"(?m)^\s*#{1,6}\s+", "", s)
    s = re.sub(r"(?m)^\s*[-*•]\s+", "", s)
    s = s.replace("**", "").replace("__", "").replace("~~", "")
    s = s.replace("[END]", "").replace("[CALLED_BACK]", "")
    s = re.sub(r"\s+", " ", s)
    return s.strip()


def _prune_expired_locked(now: float) -> None:
    expired_keys = [k for k, s in _deferred.items() if now > float(s.get("expires_at", 0))]
    for k in expired_keys:
        _deferred.pop(k, None)


def _pop_slot_locked(store: dict[str, dict[str, Any]], slot: dict[str, Any]) -> None:
    for k in list(slot.get("keys") or ()):
        if store.get(k) is slot:
            store.pop(k, None)


def _grokbot_already_called_recently(since_ts: float) -> bool:
    """Guard against duplicate callback if GrokBot already invoked `call` on modem-daemon directly."""
    import requests
    try:
        r = requests.get(
            f"{MODEM_HTTP_BASE}/audit/tail?limit=10",
            headers={"Authorization": f"Bearer {MODEM_TOKEN}"},
            timeout=5.0,
        )
        if r.status_code == 200:
            items = (r.json() or {}).get("items") or []
            for it in items:
                if it.get("action") == "call" and float(it.get("ts") or 0) >= since_ts:
                    return True
    except Exception as e:
        log.debug("audit dedup check skipped: %s", e)
    return False


def _run_deferred_callback(slot: dict[str, Any], raw_text: str) -> None:
    import requests

    req_id = slot.get("req_id", "")
    caller = str(slot.get("caller") or "").strip()
    if not caller:
        log.warning("deferred callback skipped req=%s: empty caller", req_id)
        return
    if "[CALLED_BACK]" in (raw_text or ""):
        log.info("deferred callback skipped req=%s: GrokBot marked [CALLED_BACK]", req_id)
        return

    clean = _clean_for_voice(raw_text)
    if not clean:
        log.warning("deferred callback skipped req=%s: empty cleaned reply", req_id)
        return

    # Give EC20 3s after live hangup to settle to idle/ended
    since_defer = time.time() - float(slot.get("deferred_at") or time.time())
    if since_defer < 3.0:
        time.sleep(3.0 - since_defer)

    if _grokbot_already_called_recently(float(slot.get("created_at") or time.time())):
        log.info("deferred callback skipped req=%s: GrokBot already placed an outbound call", req_id)
        return

    spoken_body = clean
    if len(spoken_body) > 220:
        cut = spoken_body[:220]
        if "。" in cut:
            cut = cut.rsplit("。", 1)[0] + "。"
        spoken_body = cut
    if spoken_body[-1] not in "。！？!?":
        spoken_body += "。"
    opening = f"喂你好，我是 GrokBot，刚才交代的事已经处理好了：{spoken_body}请问还有其他吩咐吗？"

    cb_history = list(slot.get("history") or [])
    if slot.get("user_text"):
        cb_history.append({"role": "user", "content": str(slot["user_text"])})

    payload = {
        "number": caller,
        "key": "2",
        "opening": opening,
        "history": cb_history[-6:],
        "wait_answer_s": 45,
    }
    headers = {
        "Authorization": f"Bearer {MODEM_TOKEN}",
        "Content-Type": "application/json",
    }

    for attempt in range(1, 13):
        try:
            log.info("triggering deferred callback req=%s caller=%s attempt=%d", req_id, caller, attempt)
            resp = requests.post(
                f"{MODEM_HTTP_BASE}/ivr/callback",
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers=headers,
                timeout=(5.0, 65.0),
            )
            if resp.status_code == 409:
                log.info("deferred callback line busy req=%s, retrying in 10s", req_id)
                time.sleep(10.0)
                continue
            data = resp.json() if resp.content else {}
            log.info(
                "deferred callback finished req=%s status=%s answered=%s call_id=%s state=%s",
                req_id,
                resp.status_code,
                data.get("answered"),
                data.get("call_id"),
                data.get("state"),
            )
            return
        except Exception as e:
            log.warning("deferred callback attempt=%d failed req=%s: %s", attempt, req_id, e)
            time.sleep(5.0)


def resolve_reply(target_id: str, content: Any) -> dict[str, Any]:
    text = _extract_text(content)
    now = time.time()
    with _lock:
        _prune_expired_locked(now)
        slot = _pending.get(target_id)
        if slot is not None and not slot.get("deferred"):
            slot["text"] = text
            slot["resolved"] = True
            slot["event"].set()
            log.info("voice reply resolved live req=%s target=%s len=%d", slot.get("req_id"), target_id, len(text))
            return {"ok": True, "mode": "live_call", "req_id": slot.get("req_id")}

        dslot = _deferred.get(target_id)
        if dslot is not None:
            _pop_slot_locked(_deferred, dslot)
            dslot["text"] = text
            dslot["resolved"] = True
            log.info("voice reply resolved deferred -> scheduling callback req=%s target=%s len=%d",
                     dslot.get("req_id"), target_id, len(text))
            threading.Thread(
                target=_run_deferred_callback,
                args=(dslot, text),
                name=f"voice-cb-{str(dslot.get('req_id', ''))[:8]}",
                daemon=True,
            ).start()
            return {"ok": True, "mode": "deferred_callback_scheduled", "req_id": dslot.get("req_id")}

    log.warning("voice reply target=%s not found in pending or deferred", target_id)
    return {"ok": False, "mode": "not_found"}


def _forward_and_wait(
    req_id: str,
    call_id: str,
    caller: str,
    text: str,
    history: list[dict[str, str]],
    fast_timeout_s: float,
    cancel_evt: threading.Event,
) -> tuple[str, str]:
    from core.webhook import get_session as webhook_session

    url = (os.environ.get("GROKBOT_WEBHOOK_URL") or "").strip()
    secret = (os.environ.get("GROKBOT_WEBHOOK_SECRET") or "").strip()
    if not url or not secret:
        raise RuntimeError("GROKBOT_WEBHOOK_URL or GROKBOT_WEBHOOK_SECRET missing")

    msg_id = f"voice_msg_{req_id}"
    chat_id = f"voice_chat_{call_id or req_id}"
    sender_id = f"voice_{caller or 'owner'}"
    now_ms = int(time.time() * 1000)

    hist_block = ""
    if history:
        lines = []
        for m in history[-6:]:
            if isinstance(m, dict) and m.get("content"):
                who = "机主" if m.get("role") == "user" else "GrokBot"
                lines.append(f"- {who}: {m['content']}")
        if lines:
            hist_block = "近期通话上下文：\n" + "\n".join(lines) + "\n\n"

    wait_sec = max(5, int(round(fast_timeout_s)))
    prompt = (
        f"[电话语音指令 | 来电号码:{caller or os.environ.get('OWNER_NUMBER', '<OWNER_PHONE>')} | message_id:{msg_id}]\n"
        f"{hist_block}"
        f"机主正在电话里直接对你说：「{text}」\n\n"
        f"执行与回复规则（重要）：\n"
        f"1. 请立即处理机主交代的日常事务或问题，完成后务必调用 feishu_reply(message_id=\"{msg_id}\", content=...) "
        f"用简洁自然的中文口语回复结果（两三句话讲清重点，不要输出 Markdown、代码块或链接）。\n"
        f"2. 如果你在 {wait_sec} 秒内回复，系统会在当前通话里直接读给机主听；如果任务较复杂超过 {wait_sec} 秒，"
        f"系统会先礼貌挂断电话，并在你调用 feishu_reply 时自动回拨 {caller or os.environ.get('OWNER_NUMBER', '<OWNER_PHONE>')} 把你的回复读给机主听——"
        f"因此你只需专心把任务办完并调用 feishu_reply 即可，不要自己重复调用 call 拨号（若你已主动调用 call 汇报过，请在回复末尾加 [CALLED_BACK]）。"
    )

    payload = {
        "event_id": f"voice_{req_id}",
        "message_id": msg_id,
        "chat_id": chat_id,
        "chat_type": "p2p",
        "sender_open_id": sender_id,
        "sender_type": "user",
        "message_type": "text",
        "text": prompt,
        "content": {"text": prompt},
        "mentioned": True,
        "mention_count": 1,
        "create_time": str(now_ms),
        "t_received_ms": now_ms,
        "event_type": "im.message.receive_v1",
        "received_at": now_ms,
    }

    keys = (msg_id, chat_id, sender_id)
    slot: dict[str, Any] = {
        "event": threading.Event(),
        "text": "",
        "req_id": req_id,
        "call_id": call_id,
        "caller": caller,
        "user_text": text,
        "history": list(history or []),
        "keys": keys,
        "created_at": time.time(),
        "deferred": False,
        "resolved": False,
    }
    with _lock:
        for k in keys:
            _pending[k] = slot

    posted = False
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            resp = webhook_session().post(
                url,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={"Authorization": f"Bearer {secret}", "Content-Type": "application/json"},
                timeout=(3.0, 10.0),
            )
            log.info("voice webhook posted req=%s status=%s attempt=%d", req_id, resp.status_code, attempt + 1)
            if 200 <= resp.status_code < 300:
                posted = True
                break
            last_exc = RuntimeError(f"webhook status {resp.status_code}")
        except Exception as e:
            last_exc = e
            log.warning("voice webhook post attempt=%d failed req=%s: %s", attempt + 1, req_id, e)
        if attempt < 2:
            time.sleep(0.25)

    if not posted:
        with _lock:
            _pop_slot_locked(_pending, slot)
        raise last_exc or RuntimeError("webhook post failed")

    deadline = time.monotonic() + max(3.0, float(fast_timeout_s))
    while time.monotonic() < deadline:
        if slot["event"].wait(timeout=0.15):
            with _lock:
                _pop_slot_locked(_pending, slot)
            return "reply", _clean_for_voice(str(slot["text"] or ""))
        if cancel_evt.is_set():
            break

    # Fast window elapsed (or caller hung up early while GrokBot is already working):
    # transition to deferred callback registry so GrokBot's completion triggers a phone callback!
    with _lock:
        _pop_slot_locked(_pending, slot)
        if slot.get("resolved") or slot["event"].is_set():
            return "reply", _clean_for_voice(str(slot["text"] or ""))
        now = time.time()
        _prune_expired_locked(now)
        slot["deferred"] = True
        slot["deferred_at"] = now
        slot["expires_at"] = now + DEFERRED_TTL_S
        for k in keys:
            _deferred[k] = slot

    if cancel_evt.is_set():
        log.info("caller hung up early req=%s -> kept in deferred callback queue", req_id)
        return "cancelled", ""
    log.info("fast window (%.1fs) elapsed req=%s -> deferring to callback", fast_timeout_s, req_id)
    return "deferred", ""


async def _handle_turn(ws, ws_lock: asyncio.Lock, msg: dict, cancel_map: dict[str, threading.Event]):
    req_id = str(msg.get("req_id") or "")
    call_id = str(msg.get("call_id") or "")
    caller = str(msg.get("caller") or "")
    text = str(msg.get("text") or "")
    history = msg.get("history") if isinstance(msg.get("history"), list) else []
    fast_timeout_s = float(msg.get("fast_timeout_s") or DEFAULT_FAST_TIMEOUT_S)
    cancel_evt = threading.Event()
    cancel_map[req_id] = cancel_evt

    async def _send(obj: dict):
        async with ws_lock:
            await ws.send(json.dumps(obj, ensure_ascii=False))

    try:
        mode, reply = await asyncio.to_thread(
            _forward_and_wait, req_id, call_id, caller, text, history, fast_timeout_s, cancel_evt
        )
        if mode == "reply" and reply and not cancel_evt.is_set():
            await _send({"type": "delta", "req_id": req_id, "text": reply})
        elif mode == "deferred" and not cancel_evt.is_set():
            await _send({"type": "deferred", "req_id": req_id})
    except Exception as e:
        log.warning("voice turn failed req=%s: %s", req_id, e)
        try:
            await _send({"type": "error", "req_id": req_id, "error": str(e)})
        except Exception:
            pass
    finally:
        try:
            await _send({"type": "done", "req_id": req_id})
        except Exception:
            pass
        cancel_map.pop(req_id, None)


async def _bridge_loop():
    global _connected
    import websockets

    headers = {"Authorization": f"Bearer {MODEM_TOKEN}"}
    while True:
        cancel_map: dict[str, threading.Event] = {}
        try:
            log.info("connecting voice-bridge -> %s", MODEM_WS_URL)
            async with websockets.connect(
                MODEM_WS_URL,
                additional_headers=headers,
                ping_interval=20,
                ping_timeout=10,
            ) as ws:
                _connected = True
                ws_lock = asyncio.Lock()
                log.info("voice-bridge connected to modem-daemon")
                async for raw in ws:
                    try:
                        msg = json.loads(raw)
                    except Exception:
                        continue
                    mtype = msg.get("type")
                    if mtype == "ping":
                        async with ws_lock:
                            await ws.send(json.dumps({"type": "pong", "id": msg.get("id", "")}))
                    elif mtype == "turn":
                        asyncio.create_task(_handle_turn(ws, ws_lock, msg, cancel_map))
                    elif mtype == "cancel":
                        rid = str(msg.get("req_id") or "")
                        if rid in cancel_map:
                            cancel_map[rid].set()
        except Exception as e:
            log.warning("voice-bridge disconnected: %s", e)
        finally:
            _connected = False
            for ev in cancel_map.values():
                ev.set()
        await asyncio.sleep(3)


def start_voice_bridge() -> threading.Thread:
    def _runner():
        asyncio.run(_bridge_loop())

    t = threading.Thread(target=_runner, name="fgb-voice-bridge", daemon=True)
    t.start()
    return t


def voice_status() -> dict[str, Any]:
    now = time.time()
    with _lock:
        _prune_expired_locked(now)
        pending_ids = sorted({s.get("req_id", "") for s in _pending.values()})
        deferred_ids = sorted({s.get("req_id", "") for s in _deferred.values()})
    return {
        "ok": True,
        "connected": _connected,
        "modem_ws_url": MODEM_WS_URL,
        "modem_http_base": MODEM_HTTP_BASE,
        "fast_timeout_s": DEFAULT_FAST_TIMEOUT_S,
        "deferred_ttl_s": DEFERRED_TTL_S,
        "pending_live_turns": len(pending_ids),
        "deferred_callbacks_waiting": len(deferred_ids),
        "deferred_req_ids": deferred_ids,
    }


def direct_callback(number: str, opening: str, wait_answer_s: int = 45) -> dict[str, Any]:
    """Explicitly place a preloaded GrokBot callback phone call via modem-daemon `/ivr/callback`."""
    import requests
    clean = _clean_for_voice(opening)
    if not number or not clean:
        return {"ok": False, "error": "number and opening are required"}
    resp = requests.post(
        f"{MODEM_HTTP_BASE}/ivr/callback",
        data=json.dumps({
            "number": number,
            "key": "2",
            "opening": clean,
            "history": [],
            "wait_answer_s": max(10, min(int(wait_answer_s), 60)),
        }, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": f"Bearer {MODEM_TOKEN}", "Content-Type": "application/json"},
        timeout=(5.0, 65.0),
    )
    data = resp.json() if resp.content else {}
    return {"ok": resp.status_code < 400, "http_status": resp.status_code, **data}
