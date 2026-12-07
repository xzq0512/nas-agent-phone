"""Phone Voice Call <-> GrokBot channel adapter (connects to NAS modem-daemon)."""
from __future__ import annotations

from typing import Any

from core.registry import BridgeHub, ChannelAdapter
from channels.voice import bridge

VOICE_TOOLS: list[dict[str, Any]] = [
    {
        "name": "voice_bridge_status",
        "description": "Status of the NAS phone voice bridge (WebSocket link, active voice turns, deferred callback queue).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "voice_callback",
        "description": "Dial the owner via NAS modem-daemon with ring-time preloaded TTS (<100ms instant voice on pickup) and interactive GrokBot follow-up.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "number": {"type": "string", "description": "Target phone number (e.g. 138****0000)."},
                "opening": {"type": "string", "description": "Spoken Chinese opening report (plain spoken text, no Markdown)."},
                "wait_answer_s": {"type": "integer", "default": 45},
            },
            "required": ["number", "opening"],
        },
    },
]


class VoiceChannel(ChannelAdapter):
    name = "voice"
    title = "Phone Voice Call Bridge"
    description = "Reverse WS bridge to NAS modem-daemon with 12s fast window & automatic background task phone callback."

    def start(self, hub: BridgeHub) -> None:
        bridge.start_voice_bridge()

    def health(self) -> dict[str, Any]:
        return {"ok": bridge.is_connected(), "connected": bridge.is_connected()}

    def status(self) -> dict[str, Any]:
        return bridge.voice_status()

    def tools(self) -> list[dict[str, Any]]:
        return VOICE_TOOLS

    def call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "voice_bridge_status":
            return bridge.voice_status()
        if name == "voice_callback":
            return bridge.direct_callback(
                str(args.get("number") or ""),
                str(args.get("opening") or ""),
                int(args.get("wait_answer_s") or 45),
            )
        return {"ok": False, "error": f"unknown voice tool {name}"}
