from __future__ import annotations

import json
import logging
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from feishu_ops import reply_message, send_message, wiki_health
from handlers import state
from util import id_prefix
import wiki_ops
import wiki_image

log = logging.getLogger("feishu-bridge")

TOOLS = [
    {
        "name": "feishu_status",
        "description": "Long-connection and queue status (no secrets).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "feishu_send",
        "description": "Send a Feishu message as the Grokbot app.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "receive_id": {"type": "string"},
                "receive_id_type": {
                    "type": "string",
                    "enum": ["chat_id", "open_id", "user_id", "email"],
                    "default": "chat_id",
                },
                "msg_type": {"type": "string", "default": "text"},
                "content": {},
            },
            "required": ["receive_id", "content"],
        },
    },
    {
        "name": "feishu_reply",
        "description": "Reply to a Feishu message id as the Grokbot app.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "message_id": {"type": "string"},
                "msg_type": {"type": "string", "default": "text"},
                "content": {},
            },
            "required": ["message_id", "content"],
        },
    },
    {
        "name": "feishu_wiki_health",
        "description": "Read the Grok Bot wiki space with the app tenant token.",
        "inputSchema": {
            "type": "object",
            "properties": {"space_id": {"type": "string"}},
        },
    },
    {
        "name": "feishu_wiki_list_nodes",
        "description": "List wiki space nodes. Optional parent token/URL and pagination. Uses the Grokbot app tenant token.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "space_id": {"type": "string"},
                "parent_node_token": {"type": "string"},
                "parent_url": {"type": "string"},
                "page_token": {"type": "string"},
                "page_size": {"type": "integer", "default": 50},
                "fetch_all": {"type": "boolean", "default": False}
            }
        }
    },
    {
        "name": "feishu_wiki_get_node",
        "description": "Get wiki node metadata by node token or wiki/docx URL.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "token": {"type": "string"},
                "url": {"type": "string"}
            }
        }
    },
    {
        "name": "feishu_wiki_read",
        "description": "Read a wiki/docx page as compact plain text (optional max_chars).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "token": {"type": "string"},
                "url": {"type": "string"},
                "max_chars": {"type": "integer", "default": 20000}
            }
        }
    },
    {
        "name": "feishu_wiki_create_page",
        "description": "Create a docx wiki page under a parent. Optional markdown body. dry_run validates without writing. Refuses official-guides and GRO-3 parents.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "parent_node_token": {"type": "string"},
                "parent_url": {"type": "string"},
                "space_id": {"type": "string"},
                "markdown": {"type": "string"},
                "content": {"type": "string"},
                "dry_run": {"type": "boolean", "default": False}
            },
            "required": ["title"]
        }
    },
    {
        "name": "feishu_wiki_write",
        "description": "Append markdown to an existing wiki/docx page. Prefers convert+descendant, falls back to children. mode=append only. dry_run converts without inserting. Refuses official-guides and GRO-3 pages.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "token": {"type": "string"},
                "url": {"type": "string"},
                "markdown": {"type": "string"},
                "content": {"type": "string"},
                "mode": {"type": "string", "default": "append"},
                "dry_run": {"type": "boolean", "default": False}
            }
        }
    },
    {
        "name": "feishu_wiki_rename",
        "description": "Rename a wiki node. dry_run validates without writing. Refuses official-guides and GRO-3 pages.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "token": {"type": "string"},
                "url": {"type": "string"},
                "title": {"type": "string"},
                "dry_run": {"type": "boolean", "default": False}
            },
            "required": ["title"]
        }
    },
    {
        "name": "feishu_wiki_move",
        "description": "Move a wiki node under a new parent in the same space. dry_run validates without writing. Refuses official-guides and GRO-3 pages.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "token": {"type": "string"},
                "url": {"type": "string"},
                "target_parent_token": {"type": "string"},
                "target_parent_url": {"type": "string"},
                "dry_run": {"type": "boolean", "default": False}
            }
        }
    },
    {
        "name": "feishu_wiki_insert_image",
        "description": "Insert a local image into a wiki/docx page as a real image block using the official three-step API (create block_type=27, upload_all parent_type=docx_image, replace_image). Uses the Grokbot app tenant token. Pass token/url plus image_base64 or a container file_path under /data or /tmp. dry_run validates without writing. Refuses official-guides and GRO-3 pages.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "token": {"type": "string"},
                "url": {"type": "string"},
                "image_base64": {"type": "string"},
                "file_path": {"type": "string"},
                "file_name": {"type": "string"},
                "parent_block_id": {"type": "string"},
                "after_block_id": {"type": "string"},
                "index": {"type": "integer", "default": -1},
                "dry_run": {"type": "boolean", "default": False}
            }
        }
    },
]


def _token() -> str:
    return (os.environ.get("BRIDGE_API_TOKEN") or "").strip()


def _status_payload() -> dict:
    s = state()
    out = {
        "ok": True,
        "service": "feishu-grokbot-bridge",
        "wss_connected": bool(s.get("wss_connected")),
        "wss_host": s.get("wss_host"),
        "wiki_ok": s.get("wiki_ok"),
        "events_received": s.get("events_received"),
        "events_forwarded": s.get("events_forwarded"),
        "events_dropped": s.get("events_dropped"),
        "last_event_type": s.get("last_event_type"),
        "last_event_age_sec": None,
        "last_webhook_ok": s.get("last_webhook_ok"),
        "uptime_sec": None,
    }
    if s.get("last_event_at"):
        import time

        out["last_event_age_sec"] = int(time.time() - s["last_event_at"])
    if s.get("started_at"):
        import time

        out["uptime_sec"] = int(time.time() - s["started_at"])
    return out


def _call_tool(name: str, args: dict | None) -> dict:
    args = args or {}
    t0 = time.perf_counter()
    if name == "feishu_status":
        result = _status_payload()
    elif name == "feishu_send" and str(args.get("receive_id") or "").startswith("voice_"):
        from voice_bridge import resolve_reply
        res = resolve_reply(str(args.get("receive_id") or ""), args.get("content", ""))
        ok = res.get("ok", False) if isinstance(res, dict) else bool(res)
        result = {"ok": ok, "voice_routed": True, **(res if isinstance(res, dict) else {})}
    elif name == "feishu_reply" and str(args.get("message_id") or "").startswith("voice_"):
        from voice_bridge import resolve_reply
        res = resolve_reply(str(args.get("message_id") or ""), args.get("content", ""))
        ok = res.get("ok", False) if isinstance(res, dict) else bool(res)
        result = {"ok": ok, "voice_routed": True, **(res if isinstance(res, dict) else {})}
    elif name == "feishu_send":
        result = send_message(
            args.get("receive_id") or "",
            args.get("receive_id_type") or "chat_id",
            args.get("msg_type") or "text",
            args.get("content", ""),
        )
    elif name == "feishu_reply":
        result = reply_message(
            args.get("message_id") or "",
            args.get("msg_type") or "text",
            args.get("content", ""),
        )
    elif name == "feishu_wiki_health":
        from handlers import set_wiki_ok

        result = wiki_health(args.get("space_id"))
        set_wiki_ok(bool(result.get("ok")))
    elif name == "feishu_wiki_list_nodes":
        result = wiki_ops.list_nodes(
            args.get("space_id"),
            args.get("parent_node_token"),
            args.get("parent_url"),
            args.get("page_token"),
            args.get("page_size"),
            bool(args.get("fetch_all")),
        )
    elif name == "feishu_wiki_get_node":
        result = wiki_ops.get_node(args.get("token"), args.get("url"))
    elif name == "feishu_wiki_read":
        result = wiki_ops.read_page(args.get("token"), args.get("url"), args.get("max_chars"))
    elif name == "feishu_wiki_create_page":
        result = wiki_ops.create_page(
            args.get("title") or "",
            args.get("parent_node_token"),
            args.get("parent_url"),
            args.get("space_id"),
            args.get("markdown"),
            args.get("content"),
            bool(args.get("dry_run")),
        )
    elif name == "feishu_wiki_write":
        result = wiki_ops.write_page(
            args.get("token"),
            args.get("url"),
            args.get("markdown"),
            args.get("content"),
            args.get("mode") or "append",
            bool(args.get("dry_run")),
        )
    elif name == "feishu_wiki_rename":
        result = wiki_ops.rename_node(
            args.get("token"),
            args.get("url"),
            args.get("title"),
            bool(args.get("dry_run")),
        )
    elif name == "feishu_wiki_move":
        result = wiki_ops.move_node(
            args.get("token"),
            args.get("url"),
            args.get("target_parent_token"),
            args.get("target_parent_url"),
            bool(args.get("dry_run")),
        )
    elif name == "feishu_wiki_insert_image":
        result = wiki_image.insert_image(
            args.get("token"),
            args.get("url"),
            args.get("file_path"),
            args.get("image_base64"),
            args.get("file_name"),
            args.get("parent_block_id"),
            args.get("after_block_id"),
            args.get("index"),
            bool(args.get("dry_run")),
        )
    else:
        result = {"ok": False, "error": f"unknown tool {name}"}
    duration_ms = int((time.perf_counter() - t0) * 1000)
    result.setdefault("duration_ms", duration_ms)
    target = (
        args.get("message_id")
        or args.get("receive_id")
        or args.get("token")
        or args.get("url")
        or args.get("parent_node_token")
        or args.get("target_parent_token")
        or ""
    )
    log.info(
        "phase tool name=%s ok=%s duration_ms=%s target=%s",
        name,
        int(bool(result.get("ok", True))),
        duration_ms,
        id_prefix(target) if target else "-",
    )
    return result



def _query(path: str) -> dict:
    qs = parse_qs(urlparse(path).query, keep_blank_values=False)
    out: dict = {}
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


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        # Avoid logging authorization or bodies.
        log.info("http %s", fmt % args)

    def _read_json(self) -> Any:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        # 20MB official upload_all limit plus base64/JSON overhead
        if length > 28_000_000:
            raise ValueError("body too large")
        raw = self.rfile.read(length)
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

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
        # also accept x-api-token in case a connector uses it; still "Bearer" is official
        alt = self.headers.get("X-Api-Token") or ""
        return alt == expected

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path.rstrip("/") or "/"
        if path == "/health":
            s = state()
            self._write(
                200,
                {
                    "ok": True,
                    "service": "feishu-grokbot-bridge",
                    "wss_connected": bool(s.get("wss_connected")),
                    "voice_bridge_connected": __import__("voice_bridge").is_connected(),
                },
            )
            return
        if not self._authorized():
            self._write(401, {"ok": False, "error": "unauthorized"})
            return
        if path in ("/v1/status", "/status"):
            self._write(200, _status_payload())
            return
        if path in ("/v1/wiki/health", "/wiki/health"):
            self._write(200, _call_tool("feishu_wiki_health", _query(self.path)))
            return
        if path in ("/v1/wiki/nodes", "/wiki/nodes"):
            self._write(200, _call_tool("feishu_wiki_list_nodes", _query(self.path)))
            return
        if path in ("/v1/wiki/node", "/wiki/node"):
            self._write(200, _call_tool("feishu_wiki_get_node", _query(self.path)))
            return
        if path in ("/v1/wiki/read", "/wiki/read"):
            self._write(200, _call_tool("feishu_wiki_read", _query(self.path)))
            return
        self._write(404, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path.rstrip("/") or "/"
        if path in ("/mcp", "/v1/mcp"):
            if not self._authorized():
                self._write(401, {"ok": False, "error": "unauthorized"})
                return
            try:
                body = self._read_json()
            except Exception:
                self._write(400, {"ok": False, "error": "invalid json"})
                return
            self._write(200, _mcp(body))
            return
        if not self._authorized():
            self._write(401, {"ok": False, "error": "unauthorized"})
            return
        try:
            body = self._read_json()
        except Exception:
            self._write(400, {"ok": False, "error": "invalid json"})
            return
        if path in ("/v1/send", "/send"):
            self._write(200, _call_tool("feishu_send", body if isinstance(body, dict) else {}))
            return
        if path in ("/v1/reply", "/reply"):
            self._write(200, _call_tool("feishu_reply", body if isinstance(body, dict) else {}))
            return
        if path in ("/v1/wiki/create", "/wiki/create"):
            self._write(200, _call_tool("feishu_wiki_create_page", body if isinstance(body, dict) else {}))
            return
        if path in ("/v1/wiki/write", "/wiki/write"):
            self._write(200, _call_tool("feishu_wiki_write", body if isinstance(body, dict) else {}))
            return
        if path in ("/v1/wiki/rename", "/wiki/rename"):
            self._write(200, _call_tool("feishu_wiki_rename", body if isinstance(body, dict) else {}))
            return
        if path in ("/v1/wiki/move", "/wiki/move"):
            self._write(200, _call_tool("feishu_wiki_move", body if isinstance(body, dict) else {}))
            return
        if path in ("/v1/wiki/insert_image", "/wiki/insert_image"):
            self._write(200, _call_tool("feishu_wiki_insert_image", body if isinstance(body, dict) else {}))
            return
        if path in ("/v1/tools/call", "/tools/call"):
            name = body.get("name") if isinstance(body, dict) else None
            args = body.get("arguments") if isinstance(body, dict) else {}
            self._write(200, _call_tool(str(name or ""), args if isinstance(args, dict) else {}))
            return
        self._write(404, {"ok": False, "error": "not found"})

    def do_HEAD(self) -> None:  # noqa: N802
        path = urlparse(self.path).path.rstrip("/") or "/"
        if path == "/health":
            self._write(200, b"", "text/plain")
            return
        self._write(404, b"", "text/plain")


def _mcp(body: Any) -> Any:
    if isinstance(body, list):
        return [_mcp(item) for item in body]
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
                "serverInfo": {"name": "feishu-grokbot-bridge", "version": "1.0.0"},
            },
        }
    if method in ("notifications/initialized", "initialized"):
        return {"jsonrpc": "2.0", "id": rpc_id, "result": {}}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": rpc_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": rpc_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = params.get("name") if isinstance(params, dict) else ""
        args = params.get("arguments") if isinstance(params, dict) else {}
        result = _call_tool(str(name or ""), args if isinstance(args, dict) else {})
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


def start_server(host: str, port: int) -> ThreadingHTTPServer:
    # Bind inside the container on all interfaces; host publish is LAN-only.
    httpd = ThreadingHTTPServer((host, port), Handler)
    thread = threading.Thread(target=httpd.serve_forever, name="fgb-http", daemon=True)
    thread.start()
    log.info("http api listening on %s:%s", host, port)
    return httpd
