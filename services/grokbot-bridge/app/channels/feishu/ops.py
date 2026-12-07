from __future__ import annotations

import json
import logging
import os
import time
from typing import Any

import lark_oapi as lark
from lark_oapi.api.im.v1 import (
    CreateMessageRequest,
    CreateMessageRequestBody,
    ReplyMessageRequest,
    ReplyMessageRequestBody,
)
from lark_oapi.api.wiki.v2 import GetSpaceRequest

log = logging.getLogger("feishu-bridge")

_client: lark.Client | None = None


def get_client() -> lark.Client:
    global _client
    if _client is None:
        app_id = os.environ["FEISHU_APP_ID"]
        app_secret = os.environ["FEISHU_APP_SECRET"]
        _client = (
            lark.Client.builder()
            .app_id(app_id)
            .app_secret(app_secret)
            .log_level(lark.LogLevel.INFO)
            .build()
        )
    return _client


def _content_str(msg_type: str, content: Any) -> str:
    if isinstance(content, str):
        try:
            json.loads(content)
            return content
        except Exception:
            if msg_type == "text":
                return json.dumps({"text": content}, ensure_ascii=False)
            return content
    return json.dumps(content, ensure_ascii=False)


def send_message(
    receive_id: str,
    receive_id_type: str = "chat_id",
    msg_type: str = "text",
    content: Any = "",
) -> dict:
    if not receive_id:
        return {"ok": False, "error": "receive_id required"}
    req = (
        CreateMessageRequest.builder()
        .receive_id_type(receive_id_type or "chat_id")
        .request_body(
            CreateMessageRequestBody.builder()
            .receive_id(receive_id)
            .msg_type(msg_type or "text")
            .content(_content_str(msg_type or "text", content))
            .build()
        )
        .build()
    )
    t0 = time.perf_counter()
    resp = get_client().im.v1.message.create(req)
    result = _im_result(resp, "send")
    result["duration_ms"] = int((time.perf_counter() - t0) * 1000)
    log.info("phase feishu_send ok=%s duration_ms=%s", int(bool(result.get("ok"))), result["duration_ms"])
    return result


def reply_message(message_id: str, msg_type: str = "text", content: Any = "") -> dict:
    if not message_id:
        return {"ok": False, "error": "message_id required"}
    req = (
        ReplyMessageRequest.builder()
        .message_id(message_id)
        .request_body(
            ReplyMessageRequestBody.builder()
            .msg_type(msg_type or "text")
            .content(_content_str(msg_type or "text", content))
            .build()
        )
        .build()
    )
    t0 = time.perf_counter()
    resp = get_client().im.v1.message.reply(req)
    result = _im_result(resp, "reply")
    result["duration_ms"] = int((time.perf_counter() - t0) * 1000)
    mid = result.get("message_id") or message_id
    from util import id_prefix
    log.info(
        "phase feishu_reply target=%s ok=%s duration_ms=%s out=%s",
        id_prefix(message_id),
        int(bool(result.get("ok"))),
        result["duration_ms"],
        id_prefix(mid) if mid else "-",
    )
    return result


def _im_result(resp: Any, action: str) -> dict:
    if resp is None:
        return {"ok": False, "error": f"{action} returned no response"}
    code = getattr(resp, "code", None)
    success = bool(getattr(resp, "success", lambda: False)()) if callable(getattr(resp, "success", None)) else bool(getattr(resp, "success", False))
    msg_id = None
    data = getattr(resp, "data", None)
    if data is not None:
        msg_id = getattr(data, "message_id", None)
    if success or code == 0:
        return {"ok": True, "message_id": msg_id, "code": 0}
    err = getattr(resp, "msg", None) or getattr(resp, "error", None) or "feishu api error"
    log.warning("%s failed code=%s msg=%s", action, code, err)
    return {"ok": False, "code": code, "error": str(err)}


def wiki_health(space_id: str | None = None) -> dict:
    space_id = space_id or os.environ.get("FEISHU_WIKI_SPACE_ID") or ""
    t0 = time.perf_counter()
    req = GetSpaceRequest.builder().space_id(space_id).build()
    resp = get_client().wiki.v2.space.get(req)
    success = False
    if resp is not None and callable(getattr(resp, "success", None)):
        success = bool(resp.success())
    elif resp is not None:
        success = getattr(resp, "code", None) == 0
    name = None
    data = getattr(resp, "data", None)
    space = getattr(data, "space", None) if data is not None else None
    if space is not None:
        name = getattr(space, "name", None)
    if success:
        return {
            "ok": True,
            "space_id": space_id,
            "space_id_len": len(space_id),
            "name": name,
        }
    code = getattr(resp, "code", None)
    err = getattr(resp, "msg", None) or "wiki get failed"
    log.warning("wiki health failed code=%s msg=%s", code, err)
    return {"ok": False, "space_id_len": len(space_id), "code": code, "error": str(err)}
