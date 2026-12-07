"""Voice agent backends (Hermes, OpenClaw, OpenMausBot, GrokBot reverse WS bridge)."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import queue
import re
import threading
import time
import uuid
from typing import Any, Iterator

import requests

log = logging.getLogger("phone.backends")

VOICE_SYSTEM_HINT = (
    "当前正在进行实时电话语音通话。请用简短、自然、口语化的中文回答，"
    "每次尽量控制在两三句话以内，不要输出 Markdown 格式、代码块、链接或项目符号列表。"
    "如果对方明确道别要挂电话，在回复末尾加上 [END]。"
)


def voice_sanitize(text: str) -> str:
    """Strip Markdown, code blocks, and URLs so TTS sounds natural on a phone call."""
    if not text:
        return ""
    s = re.sub(r"\[What\b[\s\S]*?earlier turn:[\s\S]*?(?:\]|$)", "", text, flags=re.I)
    s = re.sub(r"(?m)^\s*\[digest\][^\n]*$", "", s)
    s = re.sub(r"```[\s\S]*?```", " ", s)
    s = re.sub(r"`([^`]+)`", r"\1", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    s = re.sub(r"https?://\S+", "", s)
    s = re.sub(r"(?m)^\s*#{1,6}\s+", "", s)
    s = re.sub(r"(?m)^\s*[-*•]\s+", "", s)
    s = s.replace("**", "").replace("__", "").replace("~~", "")
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n{2,}", "\n", s)
    return s.strip()


class VoiceBackend:
    kind: str = "base"

    def __init__(self, key: str, cfg: dict[str, Any]):
        self.key = key
        self.cfg = cfg
        self.name = str(cfg.get("name") or key)

    def health_check(self, timeout_s: float = 1.5) -> tuple[bool, str]:
        return True, "ok"

    def stream_reply(
        self,
        user_text: str,
        *,
        call_id: str,
        caller: str,
        history: list[dict[str, str]],
        cancel_evt: threading.Event,
    ) -> Iterator[str]:
        raise NotImplementedError

    def interrupt(self, call_id: str) -> None:
        pass


class OpenAICompatBackend(VoiceBackend):
    """Streams from an OpenAI-compatible /v1/chat/completions endpoint (Hermes / OpenClaw)."""

    kind = "openai_compat"

    def __init__(self, key: str, cfg: dict[str, Any]):
        super().__init__(key, cfg)
        self.url = str(cfg.get("url", "")).rstrip("/")
        self.model = str(cfg.get("model", "hermes-agent"))
        self.token_env = str(cfg.get("token_env", ""))
        self.session_user = str(cfg.get("session_user") or cfg.get("session_key") or f"phone-{key}")
        self.agent_id = str(cfg.get("agent_id", "")).strip()
        self.system_prompt = str(cfg.get("system_prompt") or VOICE_SYSTEM_HINT)
        self.timeout_s = float(cfg.get("timeout_s", 90.0))

    def _headers(self) -> dict[str, str]:
        hdrs = {"Content-Type": "application/json"}
        tok = os.environ.get(self.token_env, "").strip() if self.token_env else str(self.cfg.get("token", "")).strip()
        if tok:
            hdrs["Authorization"] = f"Bearer {tok}"
        if self.agent_id:
            hdrs["x-openclaw-agent-id"] = self.agent_id
        return hdrs

    def _models_url(self) -> str:
        if self.url.endswith("/chat/completions"):
            return self.url[: -len("/chat/completions")] + "/models"
        return self.url + "/models"

    def health_check(self, timeout_s: float = 1.5) -> tuple[bool, str]:
        if not self.url:
            return False, "missing_url"
        try:
            r = requests.get(self._models_url(), headers=self._headers(), timeout=timeout_s)
            if r.status_code < 500:
                return True, f"http_{r.status_code}"
            return False, f"http_{r.status_code}"
        except Exception as e:
            return False, f"{type(e).__name__}: {e}"

    def stream_reply(
        self,
        user_text: str,
        *,
        call_id: str,
        caller: str,
        history: list[dict[str, str]],
        cancel_evt: threading.Event,
    ) -> Iterator[str]:
        msgs: list[dict[str, str]] = [{"role": "system", "content": self.system_prompt}]
        for m in history[-8:]:
            msgs.append({"role": m["role"], "content": m["content"]})
        msgs.append({"role": "user", "content": user_text})
        body: dict[str, Any] = {
            "model": self.model,
            "messages": msgs,
            "stream": True,
            "user": self.session_user,
        }
        r = requests.post(
            self.url,
            headers=self._headers(),
            json=body,
            stream=True,
            timeout=(min(10.0, self.timeout_s), self.timeout_s),
        )
        r.raise_for_status()
        try:
            for raw in r.iter_lines(decode_unicode=True):
                if cancel_evt.is_set():
                    break
                if not raw or not raw.startswith("data:"):
                    continue
                data = raw[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    obj = json.loads(data)
                except Exception:
                    continue
                ch = (obj.get("choices") or [{}])[0]
                delta = (ch.get("delta") or {}).get("content")
                if delta:
                    yield delta
        finally:
            try:
                r.close()
            except Exception:
                pass


class OpenMausBotBackend(VoiceBackend):
    """Streams from OpenMausBot via POST /api/bots/{bot_id}/messages + GET /api/events SSE."""

    kind = "openmausbot"

    def __init__(self, key: str, cfg: dict[str, Any]):
        super().__init__(key, cfg)
        self.base_url = str(cfg.get("base_url", "http://openmausbot:8080")).rstrip("/")
        self.bot_id = str(cfg.get("bot_id", "")).strip()
        self.thread_id = str(cfg.get("thread_id", "")).strip()
        self.token_env = str(cfg.get("token_env", "OPENMAUSBOT_TOKEN"))
        self.timeout_s = float(cfg.get("timeout_s", 90.0))

    def _headers(self) -> dict[str, str]:
        hdrs = {"Content-Type": "application/json"}
        tok = os.environ.get(self.token_env, "").strip() if self.token_env else str(self.cfg.get("token", "")).strip()
        if tok:
            hdrs["Authorization"] = f"Bearer {tok}"
        return hdrs

    def health_check(self, timeout_s: float = 1.5) -> tuple[bool, str]:
        if not self.bot_id:
            return False, "missing_bot_id"
        try:
            r = requests.get(f"{self.base_url}/api/bots", headers=self._headers(), timeout=timeout_s)
            if r.status_code == 200:
                return True, "ok"
            return False, f"http_{r.status_code}"
        except Exception as e:
            return False, f"{type(e).__name__}: {e}"

    def interrupt(self, call_id: str) -> None:
        if not self.bot_id:
            return
        try:
            requests.post(
                f"{self.base_url}/api/bots/{self.bot_id}/interrupt",
                headers=self._headers(),
                json={},
                timeout=2.0,
            )
        except Exception:
            pass

    def stream_reply(
        self,
        user_text: str,
        *,
        call_id: str,
        caller: str,
        history: list[dict[str, str]],
        cancel_evt: threading.Event,
    ) -> Iterator[str]:
        out_q: queue.Queue[str | None] = queue.Queue()
        sse_ready = threading.Event()
        sse_err: list[str] = []
        sse_resp: list[requests.Response] = []

        def _sse_reader():
            try:
                r = requests.get(
                    f"{self.base_url}/api/events",
                    headers=self._headers(),
                    stream=True,
                    timeout=(5.0, self.timeout_s),
                )
                r.raise_for_status()
                r.encoding = "utf-8"
                sse_resp.append(r)
                sse_ready.set()
                for raw in r.iter_lines(decode_unicode=True):
                    if cancel_evt.is_set():
                        break
                    if not raw or not raw.startswith("data:"):
                        continue
                    try:
                        ev = json.loads(raw[5:].strip())
                    except Exception:
                        continue
                    inner = ev.get("event") if ev.get("kind") == "runtime" and isinstance(ev.get("event"), dict) else ev
                    ev_tid = inner.get("threadId") or ev.get("threadId") or ""
                    if self.thread_id and ev_tid and ev_tid != self.thread_id:
                        continue
                    ev_type = inner.get("type", "")
                    if ev_type == "content.delta" and inner.get("streamKind") == "assistant_text":
                        delta = inner.get("delta") or ""
                        if delta:
                            out_q.put(delta)
                    elif ev_type in ("turn.completed", "turn.failed"):
                        break
            except Exception as e:
                sse_err.append(str(e))
                sse_ready.set()
            finally:
                out_q.put(None)

        th = threading.Thread(target=_sse_reader, daemon=True)
        th.start()
        sse_ready.wait(timeout=5.0)
        if sse_err:
            raise RuntimeError(f"openmausbot sse failed: {sse_err[0]}")

        prompt = f"[实时电话语音，请用简短口语中文两三句内直接回复，不要Markdown] {user_text}"
        payload: dict[str, Any] = {"text": prompt, "source": "phone"}
        if self.thread_id:
            payload["threadId"] = self.thread_id
        try:
            r = requests.post(
                f"{self.base_url}/api/bots/{self.bot_id}/messages",
                headers=self._headers(),
                json=payload,
                timeout=10.0,
            )
            r.raise_for_status()
            deadline = time.monotonic() + self.timeout_s
            while True:
                if cancel_evt.is_set():
                    self.interrupt(call_id)
                    break
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                try:
                    chunk = out_q.get(timeout=min(0.25, rem))
                except queue.Empty:
                    continue
                if chunk is None:
                    break
                yield chunk
        finally:
            for sr in sse_resp:
                try:
                    sr.close()
                except Exception:
                    pass
            th.join(timeout=1.0)


class _BridgeConn:
    def __init__(self, client_id: str, ws: Any, loop: asyncio.AbstractEventLoop):
        self.client_id = client_id
        self.ws = ws
        self.loop = loop
        self.connected_at = time.time()
        self.last_pong = self.connected_at


class GrokBotBridgeRegistry:
    """Tracks reverse WebSocket connections from remote voice agents (e.g. GrokBot)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._conns: dict[str, _BridgeConn] = {}
        self._pongs: dict[str, threading.Event] = {}
        self._streams: dict[str, queue.Queue[str | None]] = {}

    def register(self, client_id: str, ws: Any, loop: asyncio.AbstractEventLoop) -> _BridgeConn:
        conn = _BridgeConn(client_id, ws, loop)
        with self._lock:
            self._conns[client_id] = conn
        log.info("voice-bridge connected: client_id=%s", client_id)
        return conn

    def unregister(self, client_id: str, conn: _BridgeConn) -> None:
        with self._lock:
            if self._conns.get(client_id) is conn:
                self._conns.pop(client_id, None)
            for q in list(self._streams.values()):
                try:
                    q.put_nowait(None)
                except Exception:
                    pass
        log.info("voice-bridge disconnected: client_id=%s", client_id)

    def connected_clients(self) -> list[str]:
        with self._lock:
            return sorted(self._conns.keys())

    def _send_json(self, client_id: str, payload: dict[str, Any]) -> bool:
        with self._lock:
            conn = self._conns.get(client_id)
        if conn is None:
            return False
        try:
            fut = asyncio.run_coroutine_threadsafe(conn.ws.send_text(json.dumps(payload, ensure_ascii=False)), conn.loop)
            fut.result(timeout=3.0)
            return True
        except Exception as e:
            log.warning("voice-bridge send failed (%s): %s", client_id, e)
            return False

    def handle_incoming(self, client_id: str, raw_text: str) -> None:
        try:
            msg = json.loads(raw_text)
        except Exception:
            return
        mtype = msg.get("type")
        if mtype == "pong":
            pid = str(msg.get("id", ""))
            with self._lock:
                conn = self._conns.get(client_id)
                if conn:
                    conn.last_pong = time.time()
                ev = self._pongs.get(pid)
            if ev:
                ev.set()
        elif mtype == "delta":
            rid = str(msg.get("req_id", ""))
            text = str(msg.get("text", ""))
            with self._lock:
                q = self._streams.get(rid)
            if q and text:
                q.put(text)
        elif mtype == "deferred":
            rid = str(msg.get("req_id", ""))
            with self._lock:
                q = self._streams.get(rid)
            if q:
                q.put("[DEFERRED_CALLBACK]")
                q.put(None)
        elif mtype in ("done", "error"):
            rid = str(msg.get("req_id", ""))
            with self._lock:
                q = self._streams.get(rid)
            if q:
                q.put(None)

    def ping(self, client_id: str, timeout_s: float = 1.5) -> tuple[bool, str]:
        with self._lock:
            if client_id not in self._conns:
                return False, "bridge_offline"
        pid = uuid.uuid4().hex[:8]
        ev = threading.Event()
        with self._lock:
            self._pongs[pid] = ev
        try:
            if not self._send_json(client_id, {"type": "ping", "id": pid}):
                return False, "send_failed"
            if ev.wait(timeout=timeout_s):
                return True, "ok"
            return False, "pong_timeout"
        finally:
            with self._lock:
                self._pongs.pop(pid, None)

    def stream_turn(
        self,
        client_id: str,
        user_text: str,
        *,
        call_id: str,
        caller: str,
        cancel_evt: threading.Event,
        timeout_s: float = 90.0,
        fast_timeout_s: float = 12.0,
        history: list[dict[str, str]] | None = None,
    ) -> Iterator[str]:
        rid = uuid.uuid4().hex[:12]
        q: queue.Queue[str | None] = queue.Queue()
        with self._lock:
            self._streams[rid] = q
        try:
            ok = self._send_json(
                client_id,
                {
                    "type": "turn",
                    "req_id": rid,
                    "call_id": call_id,
                    "caller": caller,
                    "text": user_text,
                    "fast_timeout_s": fast_timeout_s,
                    "history": (history or [])[-6:],
                },
            )
            if not ok:
                return
            deadline = time.monotonic() + timeout_s
            while True:
                if cancel_evt.is_set():
                    self._send_json(client_id, {"type": "cancel", "req_id": rid})
                    break
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                try:
                    chunk = q.get(timeout=min(0.25, rem))
                except queue.Empty:
                    continue
                if chunk is None:
                    break
                yield chunk
        finally:
            with self._lock:
                self._streams.pop(rid, None)


VOICE_BRIDGE = GrokBotBridgeRegistry()


class GrokBotBridgeBackend(VoiceBackend):
    kind = "grokbot_bridge"

    def __init__(self, key: str, cfg: dict[str, Any]):
        super().__init__(key, cfg)
        self.client_id = str(cfg.get("client_id", "grokbot"))
        self.timeout_s = float(cfg.get("timeout_s", 90.0))
        self.fast_timeout_s = float(cfg.get("fast_timeout_s", 12.0))

    def health_check(self, timeout_s: float = 1.5) -> tuple[bool, str]:
        return VOICE_BRIDGE.ping(self.client_id, timeout_s=timeout_s)

    def stream_reply(
        self,
        user_text: str,
        *,
        call_id: str,
        caller: str,
        history: list[dict[str, str]],
        cancel_evt: threading.Event,
    ) -> Iterator[str]:
        return VOICE_BRIDGE.stream_turn(
            self.client_id,
            user_text,
            call_id=call_id,
            caller=caller,
            cancel_evt=cancel_evt,
            timeout_s=self.timeout_s,
            fast_timeout_s=self.fast_timeout_s,
            history=history,
        )


def build_backend(key: str, cfg: dict[str, Any]) -> VoiceBackend:
    kind = str(cfg.get("kind", "")).strip().lower()
    if kind in ("hermes_openai", "openclaw_openai", "openai_compat"):
        return OpenAICompatBackend(key, cfg)
    if kind == "openmausbot":
        return OpenMausBotBackend(key, cfg)
    if kind == "grokbot_bridge":
        return GrokBotBridgeBackend(key, cfg)
    raise ValueError(f"Unknown voice backend kind: {kind}")
