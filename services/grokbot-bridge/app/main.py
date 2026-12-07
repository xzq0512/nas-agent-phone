"""Grokbot-bridge v2.0 unified multi-channel daemon entrypoint."""
from __future__ import annotations

import logging
import os
import sys
from urllib.parse import urlparse

from core.logging_setup import setup_logging
from core.registry import BridgeHub
from core.util import id_prefix
from channels.feishu import FeishuChannel
from channels.voice import VoiceChannel
from gateway.http_mcp import start_gateway

log = logging.getLogger("grokbot-bridge")


def _require_env() -> None:
    required = [
        "FEISHU_APP_ID",
        "FEISHU_APP_SECRET",
        "FEISHU_BOT_OPEN_ID",
        "FEISHU_WIKI_SPACE_ID",
        "GROKBOT_WEBHOOK_URL",
        "GROKBOT_WEBHOOK_SECRET",
        "BRIDGE_API_TOKEN",
    ]
    missing = [k for k in required if not (os.environ.get(k) or "").strip()]
    if missing:
        log.error("missing required env keys: %s", ",".join(missing))
        sys.exit(2)
    log.info(
        "grokbot-bridge v2.0 env ready app_id_len=%s bot_open_id=%s wiki_space_id_len=%s webhook_host=%s",
        len(os.environ["FEISHU_APP_ID"]),
        id_prefix(os.environ["FEISHU_BOT_OPEN_ID"]),
        len(os.environ["FEISHU_WIKI_SPACE_ID"]),
        urlparse(os.environ["GROKBOT_WEBHOOK_URL"]).netloc,
    )


def main() -> None:
    setup_logging()
    _require_env()

    hub = BridgeHub()
    feishu_ch = FeishuChannel()
    voice_ch = VoiceChannel()

    # Register active scenario channels (future channels plug in right here)
    hub.register(feishu_ch)
    hub.register(voice_ch)

    port = int(os.environ.get("HTTP_PORT") or 8765)
    start_gateway(hub, "0.0.0.0", port)
    hub.start_all()

    # Run Feishu WSS long-connection loop on main thread
    feishu_ch.run_blocking_ws()


if __name__ == "__main__":
    main()
