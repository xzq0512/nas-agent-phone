"""Multi-tenant authentication, token brute-force protection, RBAC tool filtering, and MCP protocol error layering (modem-daemon v2.1)."""
from __future__ import annotations

import collections
import contextvars
import hashlib
import hmac
import json
import logging
import math
import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import yaml
from starlette.responses import JSONResponse

log = logging.getLogger("auth")

ADMIN_ONLY_TOOLS = frozenset({"answer_call", "task_update", "phone_tasks"})

CLIENT_BUSINESS_TOOLS = frozenset({
    "call", "converse", "converse_start", "converse_status", "converse_stop", "converse_whisper",
    "preload_tts",
    "say", "listen", "listen_turn", "play_audio", "send_dtmf",
    "send_sms", "list_sms",
    "call_status", "modem_status", "wait_events",
    "list_recordings", "get_recording",
    "hangup",
})

ALL_TOOLS = ADMIN_ONLY_TOOLS | CLIENT_BUSINESS_TOOLS

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")

# JSON-RPC 2.0 standard protocol error codes (Layer 2)
JSONRPC_PARSE_ERROR = -32700
JSONRPC_INVALID_REQUEST = -32600
JSONRPC_METHOD_NOT_FOUND = -32601
JSONRPC_INVALID_PARAMS = -32602


def hash_token(raw: str) -> str:
    """Compute SHA-256 hex digest of a bearer token."""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _normalize_token_hash(cfg: dict[str, Any]) -> str:
    """Accept `token_sha256`, `token: sha256:<hex>`, or legacy plaintext `token` (hashed on load)."""
    h = str(cfg.get("token_sha256", "") or "").strip().lower()
    if h and _SHA256_RE.fullmatch(h):
        return h
    raw = str(cfg.get("token", "") or "").strip()
    if not raw:
        return ""
    if raw.lower().startswith("sha256:"):
        cand = raw[7:].strip().lower()
        if _SHA256_RE.fullmatch(cand):
            return cand
    return hash_token(raw)


@dataclass(frozen=True)
class ClientIdentity:
    client_id: str
    token_hash: str                         # SHA-256 hex digest (never keep plaintext in memory)
    role: str = "client"                    # "admin" | "client"
    enabled: bool = True
    max_sms_per_hour: int = 10
    max_calls_per_hour: int = 10
    max_requests_per_min: int = 120
    allow_tools: frozenset[str] | None = None
    deny_tools: frozenset[str] = field(default_factory=frozenset)
    allow_stt: bool = True
    allow_at: bool = False
    description: str = ""

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    def can_call_tool(self, tool_name: str) -> bool:
        if not self.enabled:
            return False
        if tool_name in self.deny_tools:
            return False
        if self.allow_tools is not None:
            return tool_name in self.allow_tools
        if self.is_admin:
            return True
        return tool_name in CLIENT_BUSINESS_TOOLS

    def public_info(self) -> dict[str, Any]:
        allowed = sorted(t for t in ALL_TOOLS if self.can_call_tool(t))
        return {
            "client_id": self.client_id,
            "role": self.role,
            "is_admin": self.is_admin,
            "max_sms_per_hour": self.max_sms_per_hour,
            "max_calls_per_hour": self.max_calls_per_hour,
            "max_requests_per_min": self.max_requests_per_min,
            "allowed_tools": allowed,
            "allow_stt": self.allow_stt,
            "allow_at": self.allow_at or self.is_admin,
        }


current_client: contextvars.ContextVar[ClientIdentity | None] = contextvars.ContextVar(
    "modem_current_client", default=None
)


class SlidingWindowLimiter:
    """Thread-safe sliding window rate limiter with bounded key cardinality."""

    def __init__(self, max_keys: int = 4096):
        self._lock = threading.Lock()
        self._max_keys = max(64, int(max_keys))
        self._buckets: dict[str, collections.deque[float]] = {}

    def _prune_key(self, q: collections.deque[float], cutoff: float) -> None:
        while q and q[0] <= cutoff:
            q.popleft()

    def _evict_if_needed(self, now: float, window_s: float) -> None:
        if len(self._buckets) < self._max_keys:
            return
        cutoff = now - window_s
        empty = []
        for k, q in self._buckets.items():
            self._prune_key(q, cutoff)
            if not q:
                empty.append(k)
        for k in empty:
            self._buckets.pop(k, None)
        if len(self._buckets) >= self._max_keys:
            # Drop oldest-active keys to keep memory bounded under distributed flood
            oldest = sorted(self._buckets.items(), key=lambda kv: kv[1][-1] if kv[1] else 0.0)[: len(self._buckets) // 4 + 1]
            for k, _ in oldest:
                self._buckets.pop(k, None)

    def is_blocked(self, key: str, limit: int, window_s: float = 60.0, now: float | None = None) -> tuple[bool, int]:
        if limit <= 0:
            return False, 0
        ts = time.monotonic() if now is None else float(now)
        cutoff = ts - window_s
        with self._lock:
            q = self._buckets.get(key)
            if not q:
                return False, 0
            self._prune_key(q, cutoff)
            if len(q) >= limit:
                retry = max(1, int(math.ceil(q[0] + window_s - ts)))
                return True, retry
            return False, 0

    def consume(self, key: str, limit: int, window_s: float = 60.0, now: float | None = None) -> tuple[bool, int]:
        """Record an event and return `(allowed, retry_after_s)`."""
        if limit <= 0:
            return True, 0
        ts = time.monotonic() if now is None else float(now)
        cutoff = ts - window_s
        with self._lock:
            q = self._buckets.get(key)
            if q is None:
                self._evict_if_needed(ts, window_s)
                q = collections.deque()
                self._buckets[key] = q
            self._prune_key(q, cutoff)
            if len(q) >= limit:
                retry = max(1, int(math.ceil(q[0] + window_s - ts)))
                return False, retry
            q.append(ts)
            return True, 0


class ClientRegistry:
    """Loads multi-tenant tokens from clients.yaml (hot-reloaded on mtime change) + legacy API_TOKEN fallback."""

    def __init__(self, clients_path: str | Path, legacy_token: str = ""):
        self.path = Path(clients_path)
        self.legacy_token = (legacy_token or "").strip()
        self._lock = threading.Lock()
        self._mtime: float = -1.0
        self._clients: list[ClientIdentity] = []
        self.reload(force=True)

    def reload(self, force: bool = False) -> None:
        with self._lock:
            try:
                st = self.path.stat()
                mtime = st.st_mtime
            except FileNotFoundError:
                mtime = 0.0
            if not force and mtime == self._mtime:
                return
            loaded: list[ClientIdentity] = []
            if mtime > 0.0:
                try:
                    raw = yaml.safe_load(self.path.read_text(encoding="utf-8")) or {}
                    entries = raw.get("clients", raw) if isinstance(raw, dict) else {}
                    if isinstance(entries, dict):
                        items = [(cid, cfg) for cid, cfg in entries.items() if isinstance(cfg, dict)]
                    elif isinstance(entries, list):
                        items = [(cfg.get("id") or cfg.get("client_id"), cfg) for cfg in entries if isinstance(cfg, dict)]
                    else:
                        items = []
                    for cid, cfg in items:
                        cid = str(cid or "").strip()
                        thash = _normalize_token_hash(cfg)
                        if not cid or not thash:
                            continue
                        role = str(cfg.get("role", "client")).strip().lower()
                        is_adm = role == "admin"
                        allow_raw = cfg.get("allow_tools")
                        deny_raw = cfg.get("deny_tools") or []
                        allow_set = frozenset(str(x) for x in allow_raw) if allow_raw is not None else None
                        deny_set = frozenset(str(x) for x in deny_raw)
                        default_rpm = 300 if is_adm else 120
                        loaded.append(ClientIdentity(
                            client_id=cid,
                            token_hash=thash,
                            role="admin" if is_adm else "client",
                            enabled=bool(cfg.get("enabled", True)),
                            max_sms_per_hour=int(cfg.get("max_sms_per_hour", 10)),
                            max_calls_per_hour=int(cfg.get("max_calls_per_hour", 10)),
                            max_requests_per_min=int(cfg.get("max_requests_per_min", default_rpm)),
                            allow_tools=allow_set,
                            deny_tools=deny_set,
                            allow_stt=bool(cfg.get("allow_stt", True)),
                            allow_at=bool(cfg.get("allow_at", is_adm)),
                            description=str(cfg.get("description", "")),
                        ))
                    log.info("loaded %d clients from %s: %s", len(loaded), self.path, [c.client_id for c in loaded])
                except Exception as e:
                    log.error("failed to load %s: %s", self.path, e)
                    if self._clients:
                        return
            if self.legacy_token:
                legacy_hash = hash_token(self.legacy_token)
                if not any(hmac.compare_digest(c.token_hash, legacy_hash) for c in loaded):
                    loaded.append(ClientIdentity(
                        client_id="hermes-legacy",
                        token_hash=legacy_hash,
                        role="admin",
                        enabled=True,
                        max_sms_per_hour=int(os.environ.get("MAX_SMS_PER_HOUR", "20")),
                        max_calls_per_hour=int(os.environ.get("MAX_CALLS_PER_HOUR", "20")),
                        max_requests_per_min=300,
                        allow_stt=True,
                        allow_at=True,
                        description="Legacy API_TOKEN compatibility for Hermes profiles/STT",
                    ))
            self._clients = loaded
            self._mtime = mtime

    def authenticate(self, auth_header: str) -> ClientIdentity | None:
        """Constant-time SHA-256 lookup across all entries; returns None for unknown/malformed/disabled tokens."""
        self.reload(force=False)
        if not auth_header:
            return None
        scheme, _, value = auth_header.partition(" ")
        if scheme.lower() != "bearer":
            return None
        tok = value.strip()
        if not tok:
            return None
        presented_hash = hash_token(tok)
        matched: ClientIdentity | None = None
        for c in self._clients:
            if hmac.compare_digest(presented_hash, c.token_hash):
                matched = c
        if matched and matched.enabled:
            return matched
        return None

    def client_ids(self) -> list[str]:
        self.reload(force=False)
        return [c.client_id for c in self._clients if c.enabled]


def _jsonrpc_error_bytes(req_id: Any, code: int, message: str) -> bytes:
    payload = {"jsonrpc": "2.0", "id": req_id, "error": {"code": int(code), "message": message}}
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _validate_mcp_protocol(req_body: bytes) -> tuple[bytes | None, bool, bool]:
    """Validate Layer 2 JSON-RPC 2.0 protocol envelope before FastMCP.

    Returns `(error_response_bytes_or_None, is_tools_list, is_tools_call)`.
    Unknown tools and malformed JSON-RPC/params return JSON-RPC errors (-32700 / -32600 / -32602),
    distinct from Layer 3 tool execution refusals (`CallToolResult(isError=True)`).
    """
    if not req_body:
        return _jsonrpc_error_bytes(None, JSONRPC_PARSE_ERROR, "Empty request body; expected JSON-RPC 2.0."), False, False
    try:
        payload = json.loads(req_body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return _jsonrpc_error_bytes(None, JSONRPC_PARSE_ERROR, "Invalid JSON in MCP request body."), False, False

    if isinstance(payload, list):
        if not payload:
            return _jsonrpc_error_bytes(None, JSONRPC_INVALID_REQUEST, "Empty JSON-RPC batch."), False, False
        is_tl = any(isinstance(m, dict) and m.get("method") == "tools/list" for m in payload)
        is_tc = any(isinstance(m, dict) and m.get("method") == "tools/call" for m in payload)
        return None, is_tl, is_tc

    if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
        return _jsonrpc_error_bytes(None, JSONRPC_INVALID_REQUEST, "Not a JSON-RPC 2.0 message."), False, False

    req_id = payload.get("id")
    method = payload.get("method")
    if not isinstance(method, str) or not method:
        return _jsonrpc_error_bytes(req_id, JSONRPC_INVALID_REQUEST, "JSON-RPC request requires a string 'method'."), False, False

    if method == "tools/list":
        return None, True, False

    if method == "tools/call":
        params = payload.get("params")
        if not isinstance(params, dict):
            return _jsonrpc_error_bytes(req_id, JSONRPC_INVALID_PARAMS, "tools/call requires an object 'params'."), False, True
        name = params.get("name")
        if not isinstance(name, str) or not name.strip():
            return _jsonrpc_error_bytes(req_id, JSONRPC_INVALID_PARAMS, "tools/call requires a non-empty tool 'name'."), False, True
        if name not in ALL_TOOLS:
            return _jsonrpc_error_bytes(req_id, JSONRPC_INVALID_PARAMS, f"Unknown tool: '{name}'."), False, True
        args = params.get("arguments")
        if args is not None and not isinstance(args, dict):
            return _jsonrpc_error_bytes(req_id, JSONRPC_INVALID_PARAMS, "Tool 'arguments' must be a JSON object."), False, True
        return None, False, True

    return None, False, False


def _filter_tools_list_body(body: bytes, client: ClientIdentity) -> bytes:
    try:
        data = json.loads(body)
    except Exception:
        return body

    def filt(obj: Any) -> bool:
        changed = False
        if isinstance(obj, dict):
            res = obj.get("result")
            if isinstance(res, dict) and isinstance(res.get("tools"), list):
                before = len(res["tools"])
                res["tools"] = [t for t in res["tools"] if isinstance(t, dict) and client.can_call_tool(t.get("name", ""))]
                if len(res["tools"]) != before:
                    changed = True
        return changed

    changed = False
    if isinstance(data, dict):
        changed = filt(data)
    elif isinstance(data, list):
        for item in data:
            if filt(item):
                changed = True
    if not changed:
        return body
    return json.dumps(data, ensure_ascii=False).encode("utf-8")


def _elevate_schema_validation_errors(body: bytes) -> bytes:
    """Convert FastMCP's Pydantic argument validation `isError:true` into JSON-RPC -32602 Invalid params.

    Keeps Layer 2 (schema/protocol errors) cleanly separated from Layer 3 (tool business refusals).
    """
    try:
        data = json.loads(body)
    except Exception:
        return body

    def convert(obj: Any) -> tuple[Any, bool]:
        if not isinstance(obj, dict) or "result" not in obj:
            return obj, False
        res = obj.get("result")
        if not isinstance(res, dict) or res.get("isError") is not True:
            return obj, False
        content = res.get("content")
        if not isinstance(content, list) or not content or not isinstance(content[0], dict):
            return obj, False
        txt = str(content[0].get("text", ""))
        if ("validation error for" in txt or "validation errors for" in txt) and txt.startswith("Error executing tool "):
            # Clean up Pydantic error lines without leaking pydantic.dev doc links
            clean_lines = [
                ln.strip() for ln in txt.splitlines()
                if ln.strip() and "errors.pydantic.dev" not in ln
            ]
            msg = "; ".join(clean_lines[:4])[:300]
            return {"jsonrpc": "2.0", "id": obj.get("id"), "error": {"code": JSONRPC_INVALID_PARAMS, "message": msg}}, True
        return obj, False

    if isinstance(data, dict):
        new_obj, changed = convert(data)
        if changed:
            return json.dumps(new_obj, ensure_ascii=False).encode("utf-8")
        return body
    if isinstance(data, list):
        out = []
        any_changed = False
        for item in data:
            new_obj, ch = convert(item)
            out.append(new_obj)
            any_changed = any_changed or ch
        if any_changed:
            return json.dumps(out, ensure_ascii=False).encode("utf-8")
    return body


class MultiTenantBearerAuth:
    """ASGI middleware:
    - Uniform 401 on invalid/missing/disabled tokens (no information leakage)
    - Per-IP unauthenticated failure brute-force ceiling -> HTTP 429 + Retry-After
    - Per-token request rate ceiling -> HTTP 429 + Retry-After
    - MCP Layer 2 JSON-RPC protocol validation (-32700 / -32600 / -32602) & RBAC tools/list filtering
    """

    def __init__(
        self,
        app,
        registry: ClientRegistry,
        *,
        fail_limit_per_min: int | None = None,
        audit_fn: Callable[..., None] | None = None,
    ):
        self.app = app
        self.registry = registry
        self.fail_limit_per_min = (
            int(os.environ.get("AUTH_FAIL_LIMIT_PER_MIN", "30"))
            if fail_limit_per_min is None else int(fail_limit_per_min)
        )
        self._fail_limiter = SlidingWindowLimiter()
        self._req_limiter = SlidingWindowLimiter()
        self._audit_fn = audit_fn
        self._last_bf_audit: dict[str, float] = {}

    def _client_ip(self, scope: dict[str, Any]) -> str:
        cl = scope.get("client")
        if isinstance(cl, (tuple, list)) and cl:
            return str(cl[0])
        return "unknown"

    def _audit_bruteforce(self, ip: str, path: str) -> None:
        now = time.monotonic()
        if now - self._last_bf_audit.get(ip, 0.0) < 60.0:
            return
        self._last_bf_audit[ip] = now
        log.warning("auth brute-force rate limit triggered for ip=%s path=%s", ip, path)
        if self._audit_fn is not None:
            try:
                self._audit_fn("unauthenticated", "auth_bruteforce", target=f"{ip}:{path}",
                               ok=False, status_code=429, detail="AUTH_RATE_LIMITED")
            except Exception:
                pass

    async def _send_401(self, scope, receive, send) -> None:
        resp = JSONResponse(
            {"ok": False, "error_code": "UNAUTHORIZED", "error": "Authentication required."},
            status_code=401,
            headers={"WWW-Authenticate": "Bearer"},
        )
        await resp(scope, receive, send)

    async def _send_429(self, scope, receive, send, message: str, retry_after: int) -> None:
        resp = JSONResponse(
            {"ok": False, "error_code": "RATE_LIMITED", "error": message, "retry_after_s": retry_after},
            status_code=429,
            headers={"Retry-After": str(max(1, retry_after))},
        )
        await resp(scope, receive, send)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("path") == "/health":
            await self.app(scope, receive, send)
            return

        ip = self._client_ip(scope)
        path = scope.get("path", "")
        blocked, retry_s = self._fail_limiter.is_blocked(f"ip:{ip}", self.fail_limit_per_min, 60.0)
        if blocked:
            self._audit_bruteforce(ip, path)
            await self._send_429(scope, receive, send, "Too many authentication failures. Try again later.", retry_s)
            return

        headers = dict(scope.get("headers") or [])
        got = headers.get(b"authorization", b"").decode("latin-1")
        client = self.registry.authenticate(got)
        if client is None:
            allowed, retry_s = self._fail_limiter.consume(f"ip:{ip}", self.fail_limit_per_min, 60.0)
            if not allowed:
                self._audit_bruteforce(ip, path)
                await self._send_429(scope, receive, send, "Too many authentication failures. Try again later.", retry_s)
                return
            await self._send_401(scope, receive, send)
            return

        allowed_req, retry_req = self._req_limiter.consume(
            f"tok:{client.client_id}", client.max_requests_per_min, 60.0
        )
        if not allowed_req:
            log.warning("client '%s' exceeded request ceiling (%d/min)", client.client_id, client.max_requests_per_min)
            await self._send_429(scope, receive, send, "Too many requests for this client.", retry_req)
            return

        token = current_client.set(client)
        try:
            method = scope.get("method", "")
            if method == "POST" and path.rstrip("/") == "/mcp":
                await self._handle_mcp_post(scope, receive, send, client)
            else:
                await self.app(scope, receive, send)
        finally:
            current_client.reset(token)

    async def _handle_mcp_post(self, scope, receive, send, client: ClientIdentity):
        chunks: list[bytes] = []
        more = True
        while more:
            msg = await receive()
            if msg["type"] == "http.request":
                chunks.append(msg.get("body", b""))
                more = msg.get("more_body", False)
            else:
                more = False
        req_body = b"".join(chunks)

        err_bytes, is_tl, is_tc = _validate_mcp_protocol(req_body)
        if err_bytes is not None:
            await send({
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"application/json; charset=utf-8"),
                    (b"content-length", str(len(err_bytes)).encode("ascii")),
                ],
            })
            await send({"type": "http.response.body", "body": err_bytes, "more_body": False})
            return

        sent_body = False

        async def replay_receive():
            nonlocal sent_body
            if not sent_body:
                sent_body = True
                return {"type": "http.request", "body": req_body, "more_body": False}
            return {"type": "http.disconnect"}

        need_intercept = (is_tl and not client.is_admin) or is_tc
        if not need_intercept:
            await self.app(scope, replay_receive, send)
            return

        start_msg: dict | None = None
        is_json = False
        resp_chunks: list[bytes] = []

        async def intercept_send(msg):
            nonlocal start_msg, is_json
            if msg["type"] == "http.response.start":
                hdrs = {k.lower(): v for k, v in (msg.get("headers") or [])}
                ct = hdrs.get(b"content-type", b"").decode("latin-1").lower()
                if "application/json" in ct:
                    start_msg = msg
                    is_json = True
                    return
                await send(msg)
            elif msg["type"] == "http.response.body" and is_json:
                resp_chunks.append(msg.get("body", b""))
                if not msg.get("more_body", False):
                    raw_out = b"".join(resp_chunks)
                    out = raw_out
                    if is_tl and not client.is_admin:
                        out = _filter_tools_list_body(out, client)
                    if is_tc:
                        out = _elevate_schema_validation_errors(out)
                    new_headers = [
                        (k, v) for k, v in (start_msg.get("headers") or [])
                        if k.lower() != b"content-length"
                    ]
                    new_headers.append((b"content-length", str(len(out)).encode("ascii")))
                    await send({"type": "http.response.start", "status": start_msg["status"], "headers": new_headers})
                    await send({"type": "http.response.body", "body": out, "more_body": False})
            else:
                await send(msg)

        await self.app(scope, replay_receive, intercept_send)
