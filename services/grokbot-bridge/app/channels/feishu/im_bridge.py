from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from core.util import attr, id_prefix, parse_content, to_dict

log = logging.getLogger("feishu-bridge")

ACK_TEXT = "已收到，处理中…"
_state = {
    "started_at": time.time(),
    "events_received": 0,
    "events_forwarded": 0,
    "events_dropped": 0,
    "last_event_at": None,
    "last_event_type": None,
    "last_webhook_ok": None,
    "last_webhook_at": None,
    "wiki_ok": None,
    "wss_connected": False,
    "wss_host": None,
}
_persist_lock = threading.Lock()
_session = None
_session_lock = threading.Lock()


def state() -> dict:
    return dict(_state)


def set_wss(connected: bool, host: str | None = None) -> None:
    _state["wss_connected"] = connected
    if host:
        _state["wss_host"] = host


def set_wiki_ok(ok: bool) -> None:
    _state["wiki_ok"] = ok


def data_dir() -> Path:
    p = Path(os.environ.get("DATA_DIR") or "/data")
    p.mkdir(parents=True, exist_ok=True)
    (p / "events").mkdir(parents=True, exist_ok=True)
    return p


def _now_ms() -> int:
    return int(time.time() * 1000)


def _ms_since(t0: float) -> int:
    return int((time.perf_counter() - t0) * 1000)


def webhook_session():
    """Shared keep-alive session to the Grok Bot webhook host."""
    global _session
    with _session_lock:
        if _session is None:
            import requests
            from requests.adapters import HTTPAdapter

            sess = requests.Session()
            adapter = HTTPAdapter(pool_connections=4, pool_maxsize=8, max_retries=0)
            sess.mount("https://", adapter)
            sess.mount("http://", adapter)
            sess.headers.update({"User-Agent": "feishu-grokbot-bridge/1.1", "Connection": "keep-alive"})
            _session = sess
        return _session


def _webhook_origin() -> tuple[str, str] | None:
    url = (os.environ.get("GROKBOT_WEBHOOK_URL") or "").strip()
    if not url:
        return None
    parts = urlparse(url)
    host = parts.netloc
    if not host:
        return None
    return (parts.scheme or "https", host)


def _ping_webhook_origin(reason: str) -> None:
    origin = _webhook_origin()
    if not origin:
        return
    scheme, host = origin
    t0 = time.perf_counter()
    try:
        # Do not POST a fake task. GET warms DNS+TLS+keep-alive only.
        resp = webhook_session().get(f"{scheme}://{host}/", timeout=(2.5, 5), allow_redirects=False)
        duration_ms = _ms_since(t0)
        if reason == "warmup" or duration_ms >= 800:
            log.info(
                "phase %s webhook host=%s status=%s duration_ms=%s",
                reason,
                host,
                getattr(resp, "status_code", None),
                duration_ms,
            )
    except Exception as exc:
        log.info(
            "phase %s webhook host=%s err=%s duration_ms=%s",
            reason,
            host,
            type(exc).__name__,
            _ms_since(t0),
        )


def warmup_outbound() -> None:
    """Pre-open TLS to the webhook host and keep the connection warm."""
    _ping_webhook_origin("warmup")
    threading.Thread(target=_webhook_keepalive_loop, name="fgb-webhook-ka", daemon=True).start()


def _webhook_keepalive_loop() -> None:
    # api2.cursor.sh cold TLS from this NAS was ~3s; refresh the pooled connection.
    while True:
        time.sleep(30)
        try:
            _ping_webhook_origin("keepalive")
        except Exception:
            log.info("phase keepalive webhook loop error")


def handle_message_event(data: Any) -> None:
    """Must return quickly (<3s). Persist, start webhook+ack in the background, return."""
    t0 = time.perf_counter()
    payload = _extract_message(data)
    payload["t_received_ms"] = _now_ms()
    _accept_or_drop(payload, kind="im.message.receive_v1", t0=t0)
    log.info(
        "phase handler_return msg=%s duration_ms=%s",
        id_prefix(payload.get("message_id")),
        _ms_since(t0),
    )


def handle_card_action(data: Any) -> dict:
    t0 = time.perf_counter()
    payload = _extract_card(data)
    payload["t_received_ms"] = _now_ms()
    _accept_or_drop(payload, kind="card.action.trigger", ack_reply=False, t0=t0)
    log.info(
        "phase handler_return kind=card msg=%s duration_ms=%s",
        id_prefix(payload.get("message_id")),
        _ms_since(t0),
    )
    return {"toast": {"type": "info", "content": ACK_TEXT}}


def _accept_or_drop(payload: dict, kind: str, ack_reply: bool = True, t0: float | None = None) -> None:
    t0 = time.perf_counter() if t0 is None else t0
    _state["events_received"] += 1
    _state["last_event_at"] = time.time()
    _state["last_event_type"] = kind
    payload["event_type"] = kind
    payload["received_at"] = payload.get("t_received_ms") or _now_ms()

    create_ms = _create_time_ms(payload.get("create_time"))
    recv_ms = payload["received_at"]
    lag_ms = (recv_ms - create_ms) if create_ms else None

    reason = _drop_reason(payload)
    if reason:
        _state["events_dropped"] += 1
        log.info(
            "drop %s reason=%s chat_type=%s mentioned=%s sender=%s msg=%s duration_ms=%s",
            kind,
            reason,
            payload.get("chat_type"),
            payload.get("mentioned"),
            id_prefix(payload.get("sender_open_id")),
            id_prefix(payload.get("message_id")),
            _ms_since(t0),
        )
        _persist(payload, status="dropped", reason=reason)
        return

    path = _persist(payload, status="queued")
    persist_ms = _ms_since(t0)
    log.info(
        "accept %s chat_type=%s mentioned=%s sender=%s msg=%s persist_ms=%s feishu_to_ws_ms=%s",
        kind,
        payload.get("chat_type"),
        payload.get("mentioned"),
        id_prefix(payload.get("sender_open_id")),
        id_prefix(payload.get("message_id")),
        persist_ms,
        lag_ms if lag_ms is not None else "-",
    )
    # Critical path: start the webhook immediately. Do not wait for the ack.
    threading.Thread(
        target=_post_webhook,
        args=(payload, path, t0),
        name="fgb-webhook",
        daemon=True,
    ).start()
    if ack_reply and _ack_enabled() and payload.get("message_id"):
        threading.Thread(
            target=_send_ack,
            args=(payload, path, t0),
            name="fgb-ack",
            daemon=True,
        ).start()


def _create_time_ms(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    if n < 10_000_000_000:
        n *= 1000
    return n


def _drop_reason(payload: dict) -> str | None:
    sender = payload.get("sender_open_id") or ""
    bot_id = os.environ.get("FEISHU_BOT_OPEN_ID") or ""
    if bot_id and sender and sender == bot_id:
        return "self"
    if (payload.get("sender_type") or "").lower() == "app":
        return "app_sender"
    chat_type = (payload.get("chat_type") or "").lower()
    if chat_type in ("group", "private_group", "topic_group") and not payload.get("mentioned"):
        return "group_not_mentioned"
    allow = [
        x.strip()
        for x in (os.environ.get("FEISHU_SENDER_ALLOWLIST") or "").split(",")
        if x.strip()
    ]
    if allow and sender not in allow:
        return "not_in_allowlist"
    return None


def _send_ack(payload: dict, path: Path, t0: float) -> None:
    start_ms = _ms_since(t0)
    try:
        from channels.feishu.ops import reply_message

        result = reply_message(payload["message_id"], "text", {"text": ACK_TEXT})
        done_ms = _ms_since(t0)
        ok = bool(result.get("ok"))
        log.info(
            "phase ack msg=%s start_ms=%s duration_ms=%s done_ms=%s ok=%s code=%s",
            id_prefix(payload.get("message_id")),
            start_ms,
            result.get("duration_ms") if result.get("duration_ms") is not None else (done_ms - start_ms),
            done_ms,
            int(ok),
            result.get("code"),
        )
        if not ok:
            log.warning("ack reply failed code=%s", result.get("code"))
        _update_persist(path, extra={"ack_ok": ok, "ack_done_ms": done_ms})
    except Exception as exc:
        log.warning("ack reply error: %s duration_ms=%s", type(exc).__name__, _ms_since(t0))
        _update_persist(path, extra={"ack_ok": False})


def _ack_enabled() -> bool:
    return (os.environ.get("FEISHU_ACK_ON_RECEIVE") or "1").strip() not in (
        "0",
        "false",
        "False",
        "no",
    )


def _post_webhook(payload: dict, path: Path, t0: float) -> None:
    try:
        start_ms = _ms_since(t0)
        url = (os.environ.get("GROKBOT_WEBHOOK_URL") or "").strip()
        secret = (os.environ.get("GROKBOT_WEBHOOK_SECRET") or "").strip()
        if not url or not secret:
            log.warning("webhook skipped: url or secret missing")
            _state["last_webhook_ok"] = False
            _update_persist(path, status="webhook_failed")
            return
        host = urlparse(url).netloc
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {secret}",
            "Content-Type": "application/json",
        }
        last_err = None
        session = webhook_session()
        for attempt in range(3):
            attempt_t0 = time.perf_counter()
            try:
                resp = session.post(url, data=body, headers=headers, timeout=(2.5, 8))
                code = resp.status_code
                elapsed = _ms_since(attempt_t0)
                ok = 200 <= int(code) < 300
                _state["last_webhook_ok"] = ok
                _state["last_webhook_at"] = time.time()
                if ok:
                    _state["events_forwarded"] += 1
                    done_ms = _ms_since(t0)
                    log.info(
                        "phase webhook msg=%s host=%s status=%s attempt=%s start_ms=%s duration_ms=%s done_ms=%s",
                        id_prefix(payload.get("message_id")),
                        host,
                        code,
                        attempt + 1,
                        start_ms,
                        elapsed,
                        done_ms,
                    )
                    _update_persist(
                        path,
                        status="forwarded",
                        extra={"webhook_ok": True, "webhook_status": code, "webhook_done_ms": done_ms},
                    )
                    return
                last_err = f"status={code}"
                log.info(
                    "phase webhook retry msg=%s host=%s status=%s attempt=%s duration_ms=%s",
                    id_prefix(payload.get("message_id")),
                    host,
                    code,
                    attempt + 1,
                    elapsed,
                )
            except Exception as exc:
                last_err = type(exc).__name__
                log.info(
                    "phase webhook retry msg=%s host=%s err=%s attempt=%s duration_ms=%s",
                    id_prefix(payload.get("message_id")),
                    host,
                    last_err,
                    attempt + 1,
                    _ms_since(attempt_t0),
                )
            if attempt < 2:
                time.sleep(0.2)
        _state["last_webhook_ok"] = False
        _state["last_webhook_at"] = time.time()
        log.warning(
            "phase webhook failed host=%s err=%s attempts=3 done_ms=%s",
            host,
            last_err,
            _ms_since(t0),
        )
        _update_persist(path, status="webhook_failed", extra={"webhook_ok": False})
    except Exception:
        log.exception("background webhook failed")
        _update_persist(path, status="error")


def _persist(payload: dict, status: str, reason: str | None = None) -> Path:
    event_id = payload.get("event_id") or uuid.uuid4().hex
    record = {
        "event_id": event_id,
        "status": status,
        "reason": reason,
        "event_type": payload.get("event_type"),
        "chat_type": payload.get("chat_type"),
        "mentioned": payload.get("mentioned"),
        "message_id": payload.get("message_id"),
        "chat_id": payload.get("chat_id"),
        "sender_open_id": payload.get("sender_open_id"),
        "received_at": payload.get("received_at"),
        "payload": payload,
    }
    path = data_dir() / "events" / f"{int(time.time())}_{event_id}.json"
    with _persist_lock:
        path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
        try:
            path.chmod(0o600)
        except Exception:
            pass
    return path


def _update_persist(path: Path, status: str | None = None, extra: dict | None = None) -> None:
    try:
        with _persist_lock:
            record = json.loads(path.read_text(encoding="utf-8"))
            if status:
                record["status"] = status
            record["updated_at"] = _now_ms()
            if extra:
                record.update(extra)
            path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    except Exception:
        log.warning("could not update event file")


def _extract_message(data: Any) -> dict:
    event = attr(data, "event") or data
    message = attr(event, "message") or {}
    sender = attr(event, "sender") or {}
    sender_id = attr(sender, "sender_id") or {}
    header = attr(data, "header") or {}
    msg_type = attr(message, "message_type") or "text"
    content = attr(message, "content") or ""
    text, content_obj = parse_content(str(msg_type), content if isinstance(content, str) else json.dumps(content, ensure_ascii=False))
    mentions = attr(message, "mentions") or []
    bot_id = os.environ.get("FEISHU_BOT_OPEN_ID") or ""
    mentioned = False
    mention_count = 0
    if mentions:
        mention_count = len(mentions) if not isinstance(mentions, dict) else 1
        for m in mentions if not isinstance(mentions, dict) else [mentions]:
            mid = attr(m, "id", "open_id") or attr(m, "open_id") or ""
            if bot_id and mid == bot_id:
                mentioned = True
                break
    chat_type = attr(message, "chat_type") or attr(event, "chat_type") or ""
    return {
        "event_id": attr(header, "event_id") or uuid.uuid4().hex,
        "message_id": attr(message, "message_id"),
        "chat_id": attr(message, "chat_id"),
        "chat_type": chat_type,
        "sender_open_id": attr(sender_id, "open_id") or attr(sender, "open_id") or "",
        "sender_type": attr(sender, "sender_type") or "",
        "message_type": msg_type,
        "text": text,
        "content": content_obj,
        "mentioned": mentioned,
        "mention_count": mention_count,
        "create_time": attr(message, "create_time"),
    }


def _extract_card(data: Any) -> dict:
    event = attr(data, "event") or data
    context = attr(event, "context") or {}
    action = attr(event, "action") or {}
    operator = attr(event, "operator") or {}
    header = attr(data, "header") or {}
    action_safe = to_dict(action)
    if isinstance(action_safe, dict):
        action_safe = {
            k: action_safe.get(k)
            for k in ("tag", "value", "name", "form_value")
            if k in action_safe
        }
    return {
        "event_id": attr(header, "event_id") or uuid.uuid4().hex,
        "message_id": attr(context, "open_message_id") or attr(event, "open_message_id"),
        "chat_id": attr(context, "open_chat_id") or attr(event, "open_chat_id"),
        "chat_type": attr(context, "chat_type") or "",
        "sender_open_id": attr(operator, "open_id") or attr(event, "operator", "open_id") or "",
        "sender_type": attr(operator, "operator_type") or "",
        "mentioned": True,
        "action": action_safe,
        "text": "",
        "message_type": "card_action",
    }
