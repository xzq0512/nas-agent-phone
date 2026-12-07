"""Runtime patches for lark-oapi WebSocket client.

1. Official v2_main still drops CARD frames (card.action.trigger) by returning
   early in _handle_data_frame. Dispatch them the same way as EVENT frames.
2. The SDK forces websockets.connect(proxy=None), ignoring HTTPS_PROXY.
   If HTTPS_PROXY/HTTP_PROXY is set, honor it so the NAS can reach Feishu WSS
   through mihomo when direct access fails.
"""

from __future__ import annotations

import logging
import os

log = logging.getLogger("feishu-bridge")


def apply() -> None:
    _patch_card_frames()
    _patch_ws_proxy()


def _patch_card_frames() -> None:
    try:
        import http
        import time
        import base64
        from lark_oapi.core.const import UTF_8
        from lark_oapi.core.json import JSON
        from lark_oapi.core.log import logger
        from lark_oapi.ws.client import Client
        from lark_oapi.ws.const import (
            HEADER_BIZ_RT,
            HEADER_MESSAGE_ID,
            HEADER_SEQ,
            HEADER_SUM,
            HEADER_TRACE_ID,
            HEADER_TYPE,
        )
        from lark_oapi.ws.enum import MessageType
        from lark_oapi.ws.model import Response
        from lark_oapi.ws.client import _get_by_key
    except Exception as exc:
        log.warning("skip CARD frame patch (import failed): %s", type(exc).__name__)
        return

    async def _handle_data_frame(self, frame):
        hs = frame.headers
        msg_id = _get_by_key(hs, HEADER_MESSAGE_ID)
        trace_id = _get_by_key(hs, HEADER_TRACE_ID)
        sum_ = _get_by_key(hs, HEADER_SUM)
        seq = _get_by_key(hs, HEADER_SEQ)
        type_ = _get_by_key(hs, HEADER_TYPE)

        pl = frame.payload
        if int(sum_) > 1:
            pl = self._combine(msg_id, int(sum_), int(seq), pl)
            if pl is None:
                return

        message_type = MessageType(type_)
        logger.debug(
            self._fmt_log(
                "receive message, message_type: {}, message_id: {}, trace_id: {}",
                message_type.value,
                msg_id,
                trace_id,
            )
        )

        resp = Response(code=http.HTTPStatus.OK)
        try:
            start = int(round(time.time() * 1000))
            if message_type in (MessageType.EVENT, MessageType.CARD):
                result = self._event_handler._do_without_validation(pl)
            else:
                return
            end = int(round(time.time() * 1000))
            header = hs.add()
            header.key = HEADER_BIZ_RT
            header.value = str(end - start)
            if result is not None:
                resp.data = base64.b64encode(JSON.marshal(result).encode(UTF_8))
        except Exception as e:
            logger.error(
                self._fmt_log(
                    "handle message failed, message_type: {}, message_id: {}, trace_id: {}, err: {}",
                    message_type.value,
                    msg_id,
                    trace_id,
                    e,
                )
            )
            resp = Response(code=http.HTTPStatus.INTERNAL_SERVER_ERROR)

        frame.payload = JSON.marshal(resp).encode(UTF_8)
        await self._write_message(frame.SerializeToString())

    Client._handle_data_frame = _handle_data_frame
    log.info("applied CARD frame dispatch patch")


def _proxy_url() -> str | None:
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        val = (os.environ.get(key) or "").strip()
        if val:
            return val
    return None


def _patch_ws_proxy() -> None:
    proxy = _proxy_url()
    if not proxy:
        return
    try:
        from lark_oapi.ws import client as ws_client
    except Exception as exc:
        log.warning("skip WSS proxy patch (import failed): %s", type(exc).__name__)
        return

    orig = ws_client._ws_connect_kwargs

    def _ws_connect_kwargs(connection_headers=None):
        kwargs = orig(connection_headers)
        # Honor explicit env proxy; do not log the URL (may contain userinfo).
        kwargs["proxy"] = proxy
        return kwargs

    ws_client._ws_connect_kwargs = _ws_connect_kwargs
    host = proxy.split("@")[-1].split("/")[0] if "://" in proxy else "set"
    log.info("WSS will use HTTPS_PROXY host %s", host)
