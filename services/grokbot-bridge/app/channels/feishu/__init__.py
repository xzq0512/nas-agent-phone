"""Feishu IM & Feishu Knowledge Base (Wiki/Docx) channel adapter for Grokbot-bridge."""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any
from urllib.parse import urlparse

import lark_oapi as lark
from lark_oapi.event.callback.model.p2_card_action_trigger import (
    P2CardActionTrigger,
    P2CardActionTriggerResponse,
)

from core.registry import BridgeHub, ChannelAdapter
from channels.feishu import im_bridge, ops, patch_ws, wiki, wiki_image

log = logging.getLogger("grokbot-bridge.feishu")

FEISHU_TOOLS: list[dict[str, Any]] = [
    {
        "name": "feishu_status",
        "description": "Long-connection and bridge status (no secrets).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "feishu_send",
        "description": "Send a Feishu message as the Grokbot app (also routes voice_* targets to phone voice bridge).",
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
        "description": "Reply to a Feishu message id (or voice_msg_* phone instruction) as the Grokbot app.",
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
        "inputSchema": {"type": "object", "properties": {"space_id": {"type": "string"}}},
    },
    {
        "name": "feishu_wiki_list_nodes",
        "description": "List wiki space nodes. Optional parent token/URL and pagination.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "space_id": {"type": "string"},
                "parent_node_token": {"type": "string"},
                "parent_url": {"type": "string"},
                "page_token": {"type": "string"},
                "page_size": {"type": "integer", "default": 50},
                "fetch_all": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "feishu_wiki_get_node",
        "description": "Get wiki node metadata by node token or wiki/docx URL.",
        "inputSchema": {"type": "object", "properties": {"token": {"type": "string"}, "url": {"type": "string"}}},
    },
    {
        "name": "feishu_wiki_read",
        "description": "Read a wiki/docx page as compact plain text (optional max_chars).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "token": {"type": "string"},
                "url": {"type": "string"},
                "max_chars": {"type": "integer", "default": 20000},
            },
        },
    },
    {
        "name": "feishu_wiki_create_page",
        "description": "Create a docx wiki page under a parent. Optional markdown body.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "parent_node_token": {"type": "string"},
                "parent_url": {"type": "string"},
                "space_id": {"type": "string"},
                "markdown": {"type": "string"},
                "content": {"type": "string"},
                "dry_run": {"type": "boolean", "default": False},
            },
            "required": ["title"],
        },
    },
    {
        "name": "feishu_wiki_write",
        "description": "Append markdown to an existing wiki/docx page.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "token": {"type": "string"},
                "url": {"type": "string"},
                "markdown": {"type": "string"},
                "content": {"type": "string"},
                "mode": {"type": "string", "default": "append"},
                "dry_run": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "feishu_wiki_rename",
        "description": "Rename a wiki node.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "token": {"type": "string"},
                "url": {"type": "string"},
                "title": {"type": "string"},
                "dry_run": {"type": "boolean", "default": False},
            },
            "required": ["title"],
        },
    },
    {
        "name": "feishu_wiki_move",
        "description": "Move a wiki node under a new parent in the same space.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "token": {"type": "string"},
                "url": {"type": "string"},
                "target_parent_token": {"type": "string"},
                "target_parent_url": {"type": "string"},
                "dry_run": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "feishu_wiki_insert_image",
        "description": "Insert a local image into a wiki/docx page as a real image block.",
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
                "dry_run": {"type": "boolean", "default": False},
            },
        },
    },
]


class FeishuChannel(ChannelAdapter):
    name = "feishu"
    title = "Feishu IM & Knowledge Base Bridge"
    description = "Lark WSS single-client event stream + Feishu Wiki/Docx operations for GrokBot."

    def __init__(self) -> None:
        self._hub: BridgeHub | None = None
        self._cli: lark.ws.Client | None = None

    def start(self, hub: BridgeHub) -> None:
        self._hub = hub
        patch_ws.apply()

        def _warmup():
            try:
                im_bridge.warmup_outbound()
            except Exception as exc:
                log.info("webhook warmup error: %s", type(exc).__name__)
            try:
                result = ops.wiki_health()
                im_bridge.set_wiki_ok(bool(result.get("ok")))
                if result.get("ok"):
                    log.info("wiki health ok name=%s space_id_len=%s", result.get("name"), result.get("space_id_len"))
                else:
                    log.warning("wiki health failed code=%s error=%s", result.get("code"), result.get("error"))
            except Exception as exc:
                im_bridge.set_wiki_ok(False)
                log.warning("wiki health error: %s", type(exc).__name__)

        threading.Thread(target=_warmup, name="gb-feishu-warmup", daemon=True).start()

    def run_blocking_ws(self) -> None:
        """Run Lark official long-connection client on main thread."""
        def _on_message(data) -> None:
            try:
                im_bridge.handle_message_event(data)
            except Exception:
                log.exception("message handler error")

        def _on_card(data: P2CardActionTrigger) -> P2CardActionTriggerResponse:
            try:
                resp = im_bridge.handle_card_action(data)
            except Exception:
                log.exception("card handler error")
                resp = {"toast": {"type": "error", "content": "处理失败"}}
            return P2CardActionTriggerResponse(resp)

        def _on_read(_data) -> None:
            return

        builder = (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(_on_message)
            .register_p2_card_action_trigger(_on_card)
        )
        reg_read = getattr(builder, "register_p2_im_message_message_read_v1", None)
        if callable(reg_read):
            builder = reg_read(_on_read)

        cli = lark.ws.Client(
            os.environ["FEISHU_APP_ID"],
            os.environ["FEISHU_APP_SECRET"],
            event_handler=builder.build(),
            log_level=lark.LogLevel.INFO,
        )
        self._cli = cli
        self._track_wss(cli)
        log.info("starting feishu long connection (single client)")
        cli.start()

    def _track_wss(self, cli: lark.ws.Client) -> None:
        def loop() -> None:
            last = None
            while True:
                conn = getattr(cli, "_conn", None)
                url = getattr(cli, "_conn_url", "") or ""
                connected = conn is not None
                host = None
                if url:
                    try:
                        host = urlparse(url).netloc
                    except Exception:
                        host = "wss"
                if connected != last:
                    im_bridge.set_wss(connected, host)
                    if connected:
                        log.info("wss state=connected host=%s", host or "unknown")
                    else:
                        log.warning("wss state=disconnected")
                    last = connected
                elif connected and host:
                    im_bridge.set_wss(True, host)
                time.sleep(2)

        threading.Thread(target=loop, name="gb-wss-track", daemon=True).start()

    def health(self) -> dict[str, Any]:
        s = im_bridge.state()
        return {
            "ok": bool(s.get("wss_connected")),
            "wss_connected": bool(s.get("wss_connected")),
            "wiki_ok": s.get("wiki_ok"),
        }

    def status(self) -> dict[str, Any]:
        s = im_bridge.state()
        out = {
            "wss_connected": bool(s.get("wss_connected")),
            "wss_host": s.get("wss_host"),
            "wiki_ok": s.get("wiki_ok"),
            "events_received": s.get("events_received"),
            "events_forwarded": s.get("events_forwarded"),
            "events_dropped": s.get("events_dropped"),
            "last_event_type": s.get("last_event_type"),
            "last_event_age_sec": int(time.time() - s["last_event_at"]) if s.get("last_event_at") else None,
            "last_webhook_ok": s.get("last_webhook_ok"),
        }
        return out

    def tools(self) -> list[dict[str, Any]]:
        return FEISHU_TOOLS

    def call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        # Delegate voice_* targets to VoiceChannel seamlessly
        if name == "feishu_send" and str(args.get("receive_id") or "").startswith("voice_"):
            from channels.voice import bridge as vbridge
            res = vbridge.resolve_reply(str(args.get("receive_id") or ""), args.get("content", ""))
            return {"ok": bool(res.get("ok")), "voice_routed": True, **res}
        if name == "feishu_reply" and str(args.get("message_id") or "").startswith("voice_"):
            from channels.voice import bridge as vbridge
            res = vbridge.resolve_reply(str(args.get("message_id") or ""), args.get("content", ""))
            return {"ok": bool(res.get("ok")), "voice_routed": True, **res}

        if name == "feishu_send":
            return ops.send_message(
                args.get("receive_id") or "",
                args.get("receive_id_type") or "chat_id",
                args.get("msg_type") or "text",
                args.get("content", ""),
            )
        if name == "feishu_reply":
            return ops.reply_message(
                args.get("message_id") or "",
                args.get("msg_type") or "text",
                args.get("content", ""),
            )
        if name == "feishu_wiki_health":
            res = ops.wiki_health(args.get("space_id"))
            im_bridge.set_wiki_ok(bool(res.get("ok")))
            return res
        if name == "feishu_wiki_list_nodes":
            return wiki.list_nodes(
                args.get("space_id"),
                args.get("parent_node_token"),
                args.get("parent_url"),
                args.get("page_token"),
                args.get("page_size"),
                bool(args.get("fetch_all")),
            )
        if name == "feishu_wiki_get_node":
            return wiki.get_node(args.get("token"), args.get("url"))
        if name == "feishu_wiki_read":
            return wiki.read_page(args.get("token"), args.get("url"), args.get("max_chars"))
        if name == "feishu_wiki_create_page":
            return wiki.create_page(
                args.get("title") or "",
                args.get("parent_node_token"),
                args.get("parent_url"),
                args.get("space_id"),
                args.get("markdown"),
                args.get("content"),
                bool(args.get("dry_run")),
            )
        if name == "feishu_wiki_write":
            return wiki.write_page(
                args.get("token"),
                args.get("url"),
                args.get("markdown"),
                args.get("content"),
                args.get("mode") or "append",
                bool(args.get("dry_run")),
            )
        if name == "feishu_wiki_rename":
            return wiki.rename_node(
                args.get("token"),
                args.get("url"),
                args.get("title"),
                bool(args.get("dry_run")),
            )
        if name == "feishu_wiki_move":
            return wiki.move_node(
                args.get("token"),
                args.get("url"),
                args.get("target_parent_token"),
                args.get("target_parent_url"),
                bool(args.get("dry_run")),
            )
        if name == "feishu_wiki_insert_image":
            return wiki_image.insert_image(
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
        return {"ok": False, "error": f"unknown feishu tool {name}"}
