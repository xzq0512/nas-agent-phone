"""Unified HTTP API & MCP JSON-RPC server for Grokbot-bridge v2.0."""
from __future__ import annotations

import json
import logging
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from core.registry import BRIDGE_SERVICE_NAME, BRIDGE_VERSION, BridgeHub

log = logging.getLogger("grokbot-bridge.http")

_hub: BridgeHub | None = None


def _token() -> str:
    return (os.environ.get("BRIDGE_API_TOKEN") or "").strip()


def _query(path: str) -> dict[str, Any]:
    qs = parse_qs(urlparse(path).query, keep_blank_values=False)
    out: dict[str, Any] = {}
    for k, v in qs.items():
        if not v:
            continue
        val = v[0]
        if k in ("page_size", "max_chars"):
            try:
                out[k] = int(val)
            except ValueError:
                out[k] = val
        elif k == "fetch_all":
            out[k] = val.strip().lower() in ("1", "true", "yes")
        else:
            out[k] = val
    return out


class BridgeHttpHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        log.info("http %s", fmt % args)

    def _read_json(self) -> Any:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > 28_000_000:
            raise ValueError("body too large")
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8")) if raw else {}

    def _write(self, code: int, body: Any, content_type: str = "application/json") -> None:
        data = body if isinstance(body, (bytes, bytearray)) else json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _authorized(self) -> bool:
        expected = _token()
        if not expected:
            log.error("BRIDGE_API_TOKEN is missing")
            return False
        header = self.headers.get("Authorization") or ""
        if header == f"Bearer {expected}":
            return True
        alt = self.headers.get("X-Api-Token") or ""
        return alt == expected

    def do_HEAD(self) -> None:  # noqa: N802
        path = urlparse(self.path).path.rstrip("/") or "/"
        if path == "/health":
            self._write(200, b"", "text/plain")
            return
        self._write(404, b"", "text/plain")

    def do_GET(self) -> None:  # noqa: N802
        assert _hub is not None
        path = urlparse(self.path).path.rstrip("/") or "/"
        if path == "/health":
            self._write(200, _hub.health_payload())
            return
        if not self._authorized():
            self._write(401, {"ok": False, "error": "unauthorized"})
            return
        if path in ("/v1/status", "/status"):
            self._write(200, _hub.status_payload())
            return
        if path in ("/v1/channels", "/channels"):
            self._write(200, _hub.channels_summary())
            return
        if path in ("/v1/voice/status", "/voice/status"):
            self._write(200, _hub.dispatch_tool("voice_bridge_status", {}))
            return
        if path in ("/v1/wiki/health", "/wiki/health"):
            self._write(200, _hub.dispatch_tool("feishu_wiki_health", _query(self.path)))
            return
        if path in ("/v1/wiki/nodes", "/wiki/nodes"):
            self._write(200, _hub.dispatch_tool("feishu_wiki_list_nodes", _query(self.path)))
            return
        if path in ("/v1/wiki/node", "/wiki/node"):
            self._write(200, _hub.dispatch_tool("feishu_wiki_get_node", _query(self.path)))
            return
        if path in ("/v1/wiki/read", "/wiki/read"):
            self._write(200, _hub.dispatch_tool("feishu_wiki_read", _query(self.path)))
            return
        self._write(404, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        assert _hub is not None
        path = urlparse(self.path).path.rstrip("/") or "/"
        if not self._authorized():
            self._write(401, {"ok": False, "error": "unauthorized"})
            return
        try:
            body = self._read_json()
        except Exception:
            self._write(400, {"ok": False, "error": "invalid json"})
            return

        if path in ("/mcp", "/v1/mcp"):
            self._write(200, _handle_mcp(body))
            return

        payload = body if isinstance(body, dict) else {}
        route_map = {
            "/v1/send": "feishu_send",
            "/send": "feishu_send",
            "/v1/reply": "feishu_reply",
            "/reply": "feishu_reply",
            "/v1/wiki/create": "feishu_wiki_create_page",
            "/wiki/create": "feishu_wiki_create_page",
            "/v1/wiki/write": "feishu_wiki_write",
            "/wiki/write": "feishu_wiki_write",
            "/v1/wiki/rename": "feishu_wiki_rename",
            "/wiki/rename": "feishu_wiki_rename",
            "/v1/wiki/move": "feishu_wiki_move",
            "/wiki/move": "feishu_wiki_move",
            "/v1/wiki/insert_image": "feishu_wiki_insert_image",
            "/wiki/insert_image": "feishu_wiki_insert_image",
            "/v1/voice/callback": "voice_callback",
            "/voice/callback": "voice_callback",
        }
        if path in route_map:
            self._write(200, _hub.dispatch_tool(route_map[path], payload))
            return
        if path in ("/v1/tools/call", "/tools/call"):
            name = str(payload.get("name") or "")
            args = payload.get("arguments") if isinstance(payload.get("arguments"), dict) else {}
            self._write(200, _hub.dispatch_tool(name, args))
            return
        self._write(404, {"ok": False, "error": "not found"})


def _handle_mcp(body: Any) -> Any:
    assert _hub is not None
    if isinstance(body, list):
        return [_handle_mcp(item) for item in body]
    if not isinstance(body, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
    rpc_id = body.get("id")
    method = body.get("method") or ""
    params = body.get("params") or {}
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": BRIDGE_SERVICE_NAME, "version": BRIDGE_VERSION},
            },
        }
    if method in ("notifications/initialized", "initialized", "ping"):
        return {"jsonrpc": "2.0", "id": rpc_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": rpc_id, "result": {"tools": _hub.all_tools()}}
    if method == "tools/call":
        name = params.get("name") if isinstance(params, dict) else ""
        args = params.get("arguments") if isinstance(params, dict) else {}
        result = _hub.dispatch_tool(str(name or ""), args if isinstance(args, dict) else {})
        text = json.dumps(result, ensure_ascii=False)
        return {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "result": {
                "content": [{"type": "text", "text": text}],
                "isError": not bool(result.get("ok", True)),
                "structuredContent": result,
            },
        }
    return {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": -32601, "message": f"method not found: {method}"}}


def start_gateway(hub: BridgeHub, host: str, port: int) -> ThreadingHTTPServer:
    global _hub
    _hub = hub
    httpd = ThreadingHTTPServer((host, port), BridgeHttpHandler)
    th = threading.Thread(target=httpd.serve_forever, name="gb-http", daemon=True)
    th.start()
    log.info("grokbot-bridge gateway listening on %s:%s", host, port)
    return httpd
