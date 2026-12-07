"""Pluggable multi-channel registry & unified MCP tool router for Grokbot-bridge."""
from __future__ import annotations

import logging
import time
from typing import Any

from core.util import id_prefix
from core import webhook

log = logging.getLogger("grokbot-bridge.hub")

BRIDGE_SERVICE_NAME = "grokbot-bridge"
BRIDGE_VERSION = "2.0.0"


class ChannelAdapter:
    """Base interface for a Grokbot-bridge channel (Feishu, Voice, WeChat, NAS Events, etc.)."""

    name: str = "base"
    title: str = "Base Channel"
    description: str = ""

    def start(self, hub: "BridgeHub") -> None:
        pass

    def health(self) -> dict[str, Any]:
        return {"ok": True}

    def status(self) -> dict[str, Any]:
        return {"ok": True}

    def tools(self) -> list[dict[str, Any]]:
        return []

    def can_handle_tool(self, tool_name: str) -> bool:
        return any(t.get("name") == tool_name for t in self.tools())

    def call_tool(self, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        raise KeyError(tool_name)


class BridgeHub:
    def __init__(self) -> None:
        self.started_at = time.time()
        self._channels: dict[str, ChannelAdapter] = {}

    def register(self, channel: ChannelAdapter) -> None:
        self._channels[channel.name] = channel
        log.info("registered channel=%s (%s)", channel.name, channel.title)

    def get_channel(self, name: str) -> ChannelAdapter | None:
        return self._channels.get(name)

    def channels(self) -> list[ChannelAdapter]:
        return list(self._channels.values())

    def start_all(self) -> None:
        webhook.start_keepalive()
        for ch in self._channels.values():
            ch.start(self)

    def health_payload(self) -> dict[str, Any]:
        ch_health = {ch.name: ch.health() for ch in self._channels.values()}
        feishu_h = ch_health.get("feishu", {})
        voice_h = ch_health.get("voice", {})
        return {
            "ok": True,
            "service": BRIDGE_SERVICE_NAME,
            "version": BRIDGE_VERSION,
            # Top-level backwards-compatible flags
            "wss_connected": bool(feishu_h.get("wss_connected")),
            "voice_bridge_connected": bool(voice_h.get("connected")),
            "channels": ch_health,
        }

    def status_payload(self) -> dict[str, Any]:
        ch_status = {ch.name: ch.status() for ch in self._channels.values()}
        feishu_s = ch_status.get("feishu", {})
        voice_s = ch_status.get("voice", {})
        return {
            "ok": True,
            "service": BRIDGE_SERVICE_NAME,
            "version": BRIDGE_VERSION,
            "uptime_sec": int(time.time() - self.started_at),
            "webhook": webhook.stats(),
            "channels": ch_status,
            # Preserve legacy top-level fields expected by existing callers
            "wss_connected": bool(feishu_s.get("wss_connected")),
            "wss_host": feishu_s.get("wss_host"),
            "wiki_ok": feishu_s.get("wiki_ok"),
            "voice_bridge_connected": bool(voice_s.get("connected")),
            "events_received": feishu_s.get("events_received"),
            "events_forwarded": feishu_s.get("events_forwarded"),
            "events_dropped": feishu_s.get("events_dropped"),
            "last_event_type": feishu_s.get("last_event_type"),
            "last_event_age_sec": feishu_s.get("last_event_age_sec"),
            "last_webhook_ok": feishu_s.get("last_webhook_ok"),
        }

    def channels_summary(self) -> dict[str, Any]:
        return {
            "ok": True,
            "service": BRIDGE_SERVICE_NAME,
            "version": BRIDGE_VERSION,
            "channels": [
                {
                    "name": ch.name,
                    "title": ch.title,
                    "description": ch.description,
                    "tools_count": len(ch.tools()),
                    "health": ch.health(),
                }
                for ch in self._channels.values()
            ],
        }

    def all_tools(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = [
            {
                "name": "grokbot_bridge_status",
                "description": "Unified status across all Grokbot-bridge channels (Feishu IM/Wiki, Phone Voice, Webhook).",
                "inputSchema": {"type": "object", "properties": {}},
            }
        ]
        for ch in self._channels.values():
            out.extend(ch.tools())
        return out

    def dispatch_tool(self, name: str, args: dict[str, Any] | None) -> dict[str, Any]:
        args = args or {}
        t0 = time.perf_counter()
        if name == "grokbot_bridge_status":
            result = self.status_payload()
        elif name == "feishu_status":
            result = self.status_payload()
        else:
            result = None
            for ch in self._channels.values():
                if ch.can_handle_tool(name):
                    result = ch.call_tool(name, args)
                    break
            if result is None:
                result = {"ok": False, "error": f"unknown tool {name}"}

        duration_ms = int((time.perf_counter() - t0) * 1000)
        if isinstance(result, dict):
            result.setdefault("duration_ms", duration_ms)
        target = (
            args.get("message_id")
            or args.get("receive_id")
            or args.get("number")
            or args.get("token")
            or args.get("url")
            or args.get("parent_node_token")
            or args.get("target_parent_token")
            or ""
        )
        log.info(
            "phase tool name=%s ok=%s duration_ms=%s target=%s",
            name,
            int(bool(result.get("ok", True))) if isinstance(result, dict) else 1,
            duration_ms,
            id_prefix(str(target)) if target else "-",
        )
        return result
