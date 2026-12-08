"""modem-daemon v2.1: multi-tenant SIM voice & SMS gateway (MCP Streamable HTTP + REST API).

  MCP (streamable HTTP):  http://<nas>:8765/mcp
  HTTP:                   GET  /health                             (no auth)
                          GET  /whoami
                          GET  /status
                          GET  /audit/tail?limit=50
                          GET  /webhooks/deliveries?status=&limit= (admin only)
                          POST /webhooks/deliveries/<id>/retry     (admin only)
                          POST /sms               {"to": "...", "text": "..."}
                          GET  /sms?direction=in&since_id=0
                          GET  /events?since_id=0&wait_s=30
                          GET  /recordings/<name>
                          POST /v1/audio/transcriptions
                          GET  /at?cmd=...        (admin only)
All endpoints except /health require per-client Authorization: Bearer ***
"""
from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path

import anyio
import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, TextContent
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse

from auth import ClientIdentity, ClientRegistry, MultiTenantBearerAuth, current_client
from phone import CallConflictError, CallOwnershipError, Phone
from talk import Talker
from tasks import TaskHub
from ivr import IVRManager
from backends import VOICE_BRIDGE
from starlette.websockets import WebSocket, WebSocketDisconnect
import asyncio

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("server")

PORT = os.environ.get("MODEM_PORT", "/dev/ttyUSB2")
DATA = os.environ.get("DATA_DIR", "/data")
TOKEN = os.environ.get("API_TOKEN", "")
CLIENTS_FILE = os.environ.get("CLIENTS_FILE", str(Path(DATA) / "clients.yaml"))

registry = ClientRegistry(CLIENTS_FILE, legacy_token=TOKEN)
if not registry.client_ids():
    raise SystemExit("At least one client in clients.yaml or API_TOKEN is required")

phone = Phone(PORT, DATA)
talker = Talker(phone)
hub = TaskHub(phone, talker)
ivr = IVRManager(phone, talker, Path(DATA) / "ivr.yaml")
phone.ivr = ivr
mcp = FastMCP("nas-phone", host="0.0.0.0", port=int(os.environ.get("HTTP_PORT", "8765")),
              stateless_http=True, json_response=True)


def _client() -> ClientIdentity:
    c = current_client.get()
    if c is None:
        raise PermissionError("unauthenticated")
    return c


_POLICY_ERROR_CODES = frozenset({"FORBIDDEN", "RATE_LIMITED", "CALL_OWNED_BY_OTHER", "UNAUTHORIZED"})


def _to_tool_result(res) -> CallToolResult:
    """MCP Layer 3 tool result formatting: business/policy denials return isError=True."""
    payload = res if isinstance(res, dict) else {"ok": True, "value": res}
    is_err = payload.get("ok") is False
    if is_err:
        err_code = str(payload.get("error_code") or "TOOL_ERROR")
        layer = "policy" if err_code in _POLICY_ERROR_CODES else "business"
        out = {"error_layer": layer, **payload}
        out.setdefault("error_code", err_code)
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(out, ensure_ascii=False))],
            isError=True,
        )
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))],
        structuredContent=payload,
        isError=False,
    )


async def run(fn, *a, **kw):
    try:
        return await anyio.to_thread.run_sync(lambda: fn(*a, **kw))
    except CallOwnershipError as e:
        log.warning("%s lease denied: %s", getattr(fn, "__name__", fn), e)
        return {"ok": False, "status": 409, "error_code": "CALL_OWNED_BY_OTHER",
                "error": str(e), "call_owner": phone.call.owner_client_id}
    except CallConflictError as e:
        log.warning("%s line busy: %s", getattr(fn, "__name__", fn), e)
        return {"ok": False, "status": 409, "error_code": "LINE_BUSY",
                "error": str(e), "call_owner": phone.call.owner_client_id}
    except PermissionError as e:
        msg = str(e)
        is_rate = "rate limit" in msg.lower()
        code = 429 if is_rate else 403
        err_code = "RATE_LIMITED" if is_rate else "FORBIDDEN"
        log.warning("%s permission/rate denied: %s", getattr(fn, "__name__", fn), e)
        return {"ok": False, "status": code, "error_code": err_code, "error": msg}
    except Exception as e:
        log.warning("%s failed: %s", getattr(fn, "__name__", fn), e)
        return {"ok": False, "status": 500, "error_code": type(e).__name__.upper(),
                "error": f"{type(e).__name__}: {e}"}


async def invoke_tool(tool_name: str, fn, *a, target: str = "", **kw) -> CallToolResult:
    c = _client()
    if not c.can_call_tool(tool_name):
        msg = f"client '{c.client_id}' is not allowed to call '{tool_name}'"
        phone.audit(c.client_id, tool_name, target=target, call_id=phone.call.call_id or "",
                    ok=False, status_code=403, detail="FORBIDDEN")
        return _to_tool_result({"ok": False, "status": 403, "error_code": "FORBIDDEN", "error": msg})
    res = await run(fn, *a, **kw)
    ok = not (isinstance(res, dict) and res.get("ok") is False)
    raw_sc = res.get("status") if isinstance(res, dict) else None
    sc = raw_sc if isinstance(raw_sc, int) and not isinstance(raw_sc, bool) else (200 if ok else 500)
    detail = "" if ok else str(res.get("error_code") or res.get("error", ""))[:200]
    phone.audit(c.client_id, tool_name, target=target, call_id=phone.call.call_id or "",
                ok=ok, status_code=sc, detail=detail)
    return _to_tool_result(res)


# ---------------------------------------------------------------- MCP tools
@mcp.tool()
async def send_sms(to: str, text: str) -> CallToolResult:
    """发送短信。to=手机号（如 138****0000 或 +86138****0000），text=内容（中文可，长短信自动拆分）。"""
    c = _client()
    return await invoke_tool("send_sms", phone.send_sms, to, text,
                             target=to, client_id=c.client_id, max_per_hour=c.max_sms_per_hour)


@mcp.tool()
async def list_sms(direction: str = "in", since_id: int = 0, limit: int = 20) -> CallToolResult:
    """查看短信记录（最新在前）。direction: in=收到的, out=发出的, all=全部。"""
    def go():
        r = phone.list_sms(None if direction == "all" else direction, since_id, limit)
        return {"items": r}
    return await invoke_tool("list_sms", go, target=f"{direction}:{since_id}")


@mcp.tool()
async def wait_events(since_id: int = 0, wait_s: int = 30) -> CallToolResult:
    """获取电话/短信事件（incoming_call、call_answered、call_ended、sms_received、job_done…）。
    传上次拿到的最大 id 作为 since_id；没有新事件时最多等待 wait_s 秒（长轮询）。"""
    def go():
        r = phone.events(since_id, wait_s)
        return {"events": r, "last_id": max([e["id"] for e in r], default=since_id)}
    return await invoke_tool("wait_events", go, target=f"since:{since_id}")


@mcp.tool()
async def call(number: str, wait_answer_s: int = 45, preload_text: str = "") -> CallToolResult:
    """拨打电话，等待对方接听（最多 wait_answer_s 秒）。返回通话状态；state=active 表示已接通。
    preload_text: 可选开场白预热文本；ATD 拨号发出后仅在振铃期后台预合成 8k PCM 写入缓存，接通后【不会自动播放】！
    接通（state=active）后必须立即调用 converse(opening=播报文本, ...) 或 say(text=...) 才会实际发声（命中缓存秒播）。"""
    c = _client()

    def go():
        res = phone.dial(number, wait_answer_s, client_id=c.client_id,
                         max_per_hour=c.max_calls_per_hour, preload_text=preload_text)
        if isinstance(res, dict) and res.get("state") == "active" and preload_text and preload_text.strip():
            res = dict(res)
            res["preload_cached_not_played"] = True
            res["next_action_hint"] = (
                "preload_text 仅完成缓存预合成，尚未播放；请立即调用 converse(opening=播报文本, ...) 或 say(text=...) 触发播报。"
            )
        return res

    return await invoke_tool("call", go, target=number)


@mcp.tool()
async def answer_call(preload_text: str = "") -> CallToolResult:
    """接听当前来电（仅 Hermes 主控权限）。可选 preload_text 提前预热开场白 PCM 缓存（不会自动播放，接通后需调用 say 或 converse(opening=...) 触发发声）。"""
    c = _client()
    return await invoke_tool("answer_call", phone.answer, client_id=c.client_id, preload_text=preload_text)


@mcp.tool()
async def preload_tts(text: str, wait: bool = False) -> CallToolResult:
    """预合成并转码 TTS 为 EC20 原生 8k/16bit/mono PCM，写入内存与 /data/tts_cache/ 本地缓存（仅预热缓存，不会自动播放；实际发声需调用 say 或 converse(opening=...)）。
    可在拨号前、振铃期或任意时刻调用；wait=False 立即返回后台异步执行，wait=True 等待合成完成。"""
    return await invoke_tool("preload_tts", phone.preload_tts, text, wait, target=f"len={len(text)}")


@mcp.tool()
async def hangup() -> CallToolResult:
    """挂断当前通话（非主控端仅可挂断自己发起的通话）。"""
    c = _client()
    return await invoke_tool("hangup", phone.hangup, client_id=c.client_id, is_admin=c.is_admin)


@mcp.tool()
async def call_status() -> CallToolResult:
    """当前通话状态：idle / dialing / alerting / incoming / active / ended，以及号码、归属端、时长。"""
    return await invoke_tool("call_status", lambda: phone.status()["call"])


@mcp.tool()
async def say(text: str, engine: str = "auto") -> CallToolResult:
    """在通话中对对方说话（文字转语音）。说完才返回。
    engine: module=模组内置 TTS（快、机械音），nas=NAS 上的 TTS 服务，auto=默认自动。"""
    c = _client()
    return await invoke_tool("say", phone.say, text, engine,
                             target=f"len={len(text)}", client_id=c.client_id, is_admin=c.is_admin)


@mcp.tool()
async def play_audio(url: str) -> CallToolResult:
    """在通话中给对方播放一段音频（url 指向 wav/mp3 等任意格式，自动转码，单段约 90 秒以内）。"""
    import urllib.request
    c = _client()

    def go():
        phone.require_call_owner(c.client_id, is_admin=c.is_admin)
        data = urllib.request.urlopen(url, timeout=60).read()
        return phone.play_audio_bytes(data, client_id=c.client_id, is_admin=c.is_admin)
    return await invoke_tool("play_audio", go, target=url[:120])


@mcp.tool()
async def listen(seconds: int = 8, transcribe: bool = True) -> CallToolResult:
    """在通话中听对方说话 seconds 秒（1–45），返回录音文件名和识别文字 text。"""
    c = _client()
    return await invoke_tool("listen", phone.listen, seconds, transcribe,
                             target=f"{seconds}s", client_id=c.client_id, is_admin=c.is_admin)


@mcp.tool()
async def listen_turn(max_s: int = 15, start_timeout_s: int = 6, ack: str = "") -> CallToolResult:
    """低延迟地听对方说一句话：检测到对方说完（约0.8秒静音）就立即返回识别文字 text。"""
    c = _client()

    def go():
        phone.require_call_owner(c.client_id, is_admin=c.is_admin)
        return talker.listen_turn(max_s, start_timeout_s, 0.8, 1.0, True, ack)
    return await invoke_tool("listen_turn", go, target=f"max={max_s}s")


@mcp.tool()
async def converse(instructions: str = "", opening: str = "喂，你好，可以听到吗？", max_turns: int = 10,
                   hangup_at_end: bool = True, preload_text: str = "") -> CallToolResult:
    """在已接通的电话里同步进行多轮自然对话，结束后返回完整 transcript。长通话建议用 converse_start 异步执行。
    opening: 接通后立即向对方播报的开场白文本；除非已用 say() 播报过，切勿传空字符串 ""（若本通电话尚未发声且 call 时传入过 preload_text，传空 opening 会自动回退播报该 preload_text）。"""
    c = _client()

    def go():
        phone.require_call_owner(c.client_id, is_admin=c.is_admin)
        return talker.converse(instructions, opening, max_turns, "", hangup_at_end, preload_text=preload_text)
    return await invoke_tool("converse", go, target=f"turns={max_turns},open={len((opening or '').strip())}")


@mcp.tool()
async def converse_start(instructions: str = "", opening: str = "喂，你好，可以听到吗？", max_turns: int = 10,
                         hangup_at_end: bool = True, preload_text: str = "") -> CallToolResult:
    """异步启动多轮电话对话，立即返回 job_id 与 call_id，避免客户端超时；之后用 converse_status 轮询结果。
    opening: 启动后立即播报的开场白文本；切勿在未发声时传空字符串 ""（若本通电话尚未发声且有 preload_text，传空 opening 会自动回退播报该 preload_text）。
    preload_text: 可选预备文本，启动时异步预合成进内存和 /data/tts_cache/。"""
    c = _client()
    return await invoke_tool("converse_start", talker.converse_start,
                             instructions, opening, max_turns, hangup_at_end,
                             target=f"turns={max_turns},open={len((opening or '').strip())}",
                             client_id=c.client_id, is_admin=c.is_admin,
                             preload_text=preload_text)


@mcp.tool()
async def converse_status(job_id: str) -> CallToolResult:
    """查询异步电话对话任务的状态与对话记录（running / done / stopped / error）。"""
    c = _client()
    return await invoke_tool("converse_status", talker.converse_status, job_id,
                             target=job_id, client_id=c.client_id, is_admin=c.is_admin)


@mcp.tool()
async def converse_stop(job_id: str, hangup: bool = True) -> CallToolResult:
    """中止异步电话对话任务，并可选挂断当前通话。"""
    c = _client()
    return await invoke_tool("converse_stop", talker.converse_stop, job_id, hangup,
                             target=job_id, client_id=c.client_id, is_admin=c.is_admin)


@mcp.tool()
async def converse_whisper(job_id: str, text: str) -> CallToolResult:
    """向进行中的异步电话对话实时注入耳语指令（对方不可见，AI 下一轮立即按此纠偏）。"""
    c = _client()
    return await invoke_tool("converse_whisper", talker.converse_whisper, job_id, text,
                             target=job_id, client_id=c.client_id, is_admin=c.is_admin)


@mcp.tool()
async def task_update(task_id: int, status: str, result: str) -> CallToolResult:
    """电话任务回报（仅 Hermes 主控权限）。"""
    return await invoke_tool("task_update", hub.update, task_id, status, result, target=f"#{task_id}:{status}")


@mcp.tool()
async def phone_tasks(limit: int = 10) -> CallToolResult:
    """列出最近的电话任务及状态（仅 Hermes 主控权限）。"""
    return await invoke_tool("phone_tasks", lambda: {"ok": True, "tasks": hub.recent(limit)}, target=f"limit={limit}")


@mcp.tool()
async def send_dtmf(keys: str) -> CallToolResult:
    """通话中发送按键音（0-9 * # A-D），用于操作对方的语音菜单。"""
    c = _client()
    return await invoke_tool("send_dtmf", phone.send_dtmf, keys,
                             target=keys, client_id=c.client_id, is_admin=c.is_admin)


@mcp.tool()
async def modem_status() -> CallToolResult:
    """模组状态：串口、信号、运营商、SIM、当前通话。"""
    return await invoke_tool("modem_status", phone.status)


@mcp.tool()
async def list_recordings(limit: int = 20, number: str = "") -> CallToolResult:
    """列出通话双轨录音记录（最新在前）。可按 number 过滤号码，limit 默认 20（上限 200）。"""
    return await invoke_tool("list_recordings", phone.recorder.list_recordings, limit, number,
                             target=f"limit={limit},number={number}")


@mcp.tool()
async def get_recording(call_id: str) -> CallToolResult:
    """按 call_id 获取通话录音完整元数据（号码、方向、起止时间、时长、transcript、sha256、文件路径与下载 URL）。"""
    return await invoke_tool("get_recording", phone.recorder.get_recording, call_id, target=call_id)


# ---------------------------------------------------------------- HTTP routes
@mcp.custom_route("/health", methods=["GET"])
async def health(_: Request):
    return JSONResponse({
        "ok": True,
        "gateway_version": "2.1",
        "modem_connected": phone.modem.connected.is_set(),
        "call": phone.call.state,
        "call_owner": phone.call.owner_client_id,
        "clients_count": len(registry.client_ids()),
        "webhooks": phone.webhook_stats(),
    })


@mcp.custom_route("/webhooks/deliveries", methods=["GET"])
async def http_webhook_deliveries(req: Request):
    c = _client()
    if not c.is_admin:
        phone.audit(c.client_id, "http_webhook_deliveries", ok=False, status_code=403, detail="FORBIDDEN")
        return JSONResponse({"ok": False, "error_code": "FORBIDDEN", "error": "admin only"}, status_code=403)
    q = req.query_params
    status = (q.get("status") or "").strip() or None
    limit = max(1, min(int(q.get("limit", 50)), 200))
    items = await run(phone.webhook_deliveries, status, limit)
    stats = await run(phone.webhook_stats)
    return JSONResponse({"ok": True, "stats": stats, "items": items})


@mcp.custom_route("/webhooks/deliveries/{delivery_id:int}/retry", methods=["POST"])
async def http_webhook_retry(req: Request):
    c = _client()
    if not c.is_admin:
        phone.audit(c.client_id, "http_webhook_retry", ok=False, status_code=403, detail="FORBIDDEN")
        return JSONResponse({"ok": False, "error_code": "FORBIDDEN", "error": "admin only"}, status_code=403)
    did = int(req.path_params["delivery_id"])
    row = await run(phone.retry_webhook_delivery, did)
    if row is None:
        return JSONResponse({"ok": False, "error_code": "NOT_FOUND", "error": f"delivery {did} not found"}, status_code=404)
    phone.audit(c.client_id, "http_webhook_retry", target=str(did), ok=True, status_code=200)
    return JSONResponse({"ok": True, "delivery": row})


@mcp.custom_route("/whoami", methods=["GET"])
async def http_whoami(_: Request):
    return JSONResponse({"ok": True, **(_client().public_info())})


@mcp.custom_route("/status", methods=["GET"])
async def http_status(_: Request):
    c = _client()
    res = await run(phone.status)
    phone.audit(c.client_id, "http_status", ok=True, status_code=200)
    return JSONResponse(res)


@mcp.custom_route("/audit/tail", methods=["GET"])
async def http_audit_tail(req: Request):
    c = _client()
    q = req.query_params
    limit = max(1, min(int(q.get("limit", 50)), 500))
    req_cid = q.get("client_id")
    if not c.is_admin:
        req_cid = c.client_id
    rows = await run(phone.audit_tail, limit, req_cid)
    return JSONResponse({"ok": True, "items": rows})


@mcp.custom_route("/sms", methods=["GET", "POST"])
async def http_sms(req: Request):
    c = _client()
    if req.method == "POST":
        if not c.can_call_tool("send_sms"):
            return JSONResponse({"ok": False, "error_code": "FORBIDDEN"}, status_code=403)
        body = await req.json()
        to = body.get("to", "")
        res = await run(phone.send_sms, to, body.get("text", ""),
                        client_id=c.client_id, max_per_hour=c.max_sms_per_hour)
        sc = res.get("status", 200) if isinstance(res, dict) else 200
        phone.audit(c.client_id, "http_send_sms", target=to, ok=res.get("ok", True) if isinstance(res, dict) else True, status_code=sc)
        return JSONResponse(res, status_code=sc if sc in (400, 403, 409, 429) else 200)
    q = req.query_params
    return JSONResponse(await run(phone.list_sms, q.get("direction"), int(q.get("since_id", 0)), int(q.get("limit", 50))))


@mcp.custom_route("/events", methods=["GET"])
async def http_events(req: Request):
    q = req.query_params
    return JSONResponse(await run(phone.events, int(q.get("since_id", 0)), float(q.get("wait_s", 0))))


@mcp.custom_route("/at", methods=["GET"])
async def http_at(req: Request):
    """Diagnostics: read-only AT queries only (admin only)."""
    c = _client()
    if not (c.is_admin or c.allow_at):
        phone.audit(c.client_id, "http_at", ok=False, status_code=403, detail="FORBIDDEN")
        return PlainTextResponse("forbidden", status_code=403)
    cmd = req.query_params.get("cmd", "").strip()
    if not re.fullmatch(r"(ATI|AT[+*][A-Z0-9]+(=\?|\?)|AT\*IMSRCFG=\"switch\")", cmd, re.I):
        return PlainTextResponse("only read-only queries are allowed", status_code=400)
    phone.audit(c.client_id, "http_at", target=cmd, ok=True, status_code=200)
    return JSONResponse(await run(phone.modem.raw, cmd, 10))


@mcp.custom_route("/v1/audio/transcriptions", methods=["POST"])
async def http_transcribe(req: Request):
    """OpenAI-compatible speech-to-text on the local whisper/sensevoice model."""
    c = _client()
    if not (c.is_admin or c.allow_stt):
        return JSONResponse({"error": {"message": "forbidden"}}, status_code=403)
    form = await req.form()
    f = form.get("file")
    if f is None or not hasattr(f, "read"):
        return JSONResponse({"error": {"message": "file is required"}}, status_code=400)
    data = await f.read()
    r = await run(phone.transcribe_bytes, data)
    if isinstance(r, dict):
        return JSONResponse({"error": {"message": r.get("error", "failed")}}, status_code=500)
    if form.get("response_format") == "text":
        return PlainTextResponse(r)
    return JSONResponse({"text": r})


@mcp.custom_route("/recordings", methods=["GET"])
async def http_recordings_list(req: Request):
    q = req.query_params
    limit = int(q.get("limit", 20))
    number = q.get("number", "")
    return JSONResponse(await run(phone.recorder.list_recordings, limit, number))


@mcp.custom_route("/recordings/{rel_path:path}", methods=["GET"])
async def http_recording(req: Request):
    rel_path = req.path_params["rel_path"]
    if not re.fullmatch(r"(?:\d{4}/\d{2}/)?[\w.-]+\.(?:wav|opus|json)", rel_path):
        return PlainTextResponse("bad name", status_code=400)
    root = (Path(DATA) / "recordings").resolve()
    path = (root / rel_path).resolve()
    try:
        path.relative_to(root)
    except ValueError:
        return PlainTextResponse("bad name", status_code=400)
    if not path.is_file():
        return PlainTextResponse("not found", status_code=404)
    media = {".wav": "audio/wav", ".opus": "audio/ogg", ".json": "application/json"}.get(
        path.suffix.lower(), "application/octet-stream"
    )
    return FileResponse(path, media_type=media)



@mcp.custom_route("/ivr/status", methods=["GET"])
async def http_ivr_status(req: Request):
    return JSONResponse(await run(ivr.status))


@mcp.custom_route("/ivr/reload", methods=["POST"])
async def http_ivr_reload(req: Request):
    c = _client()
    if not c.is_admin:
        return JSONResponse({"ok": False, "error": "admin_only"}, status_code=403)
    await run(ivr.reload, True)
    return JSONResponse({"ok": True, "status": await run(ivr.status)})


@mcp.custom_route("/ivr/callback", methods=["POST"])
async def http_ivr_callback(req: Request):
    c = _client()
    if not (c.is_admin or c.client_id in ("grokbot", "hermes", "hermes-legacy")):
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
    body = await req.json()
    number = str(body.get("number") or "").strip()
    key = str(body.get("key") or "2").strip()
    opening = str(body.get("opening") or "").strip()
    history = body.get("history") if isinstance(body.get("history"), list) else []
    wait_answer_s = max(10, min(int(body.get("wait_answer_s", 45)), 60))
    res = await run(ivr.start_callback, number, key, opening, history, wait_answer_s)
    sc = res.get("status", 200) if isinstance(res, dict) else 200
    phone.audit(
        c.client_id,
        "http_ivr_callback",
        target=f"{number}:key={key}",
        ok=bool(res.get("ok", True)) if isinstance(res, dict) else True,
        status_code=sc,
    )
    return JSONResponse(res, status_code=sc if sc in (400, 403, 409, 429, 500) else 200)


@mcp.custom_route("/ivr/test", methods=["POST"])
async def http_ivr_test(req: Request):
    c = _client()
    if not c.is_admin:
        return JSONResponse({"ok": False, "error": "admin_only"}, status_code=403)
    body = await req.json()
    key = str(body.get("key", "1"))
    text = str(body.get("text", "你好，只回复两个字：正常"))
    return JSONResponse(await run(ivr.test_backend, key, text))


def _mount_voice_bridge(asgi_app):
    async def ws_voice_bridge(ws: WebSocket):
        auth_hdr = ws.headers.get("authorization", "")
        if not auth_hdr and ws.query_params.get("token"):
            auth_hdr = f"Bearer {ws.query_params.get('token')}"
        client = registry.authenticate(auth_hdr)
        if client is None:
            await ws.close(code=4401)
            return
        client_id = (ws.query_params.get("client_id") or client.client_id or "grokbot").strip()
        await ws.accept()
        loop = asyncio.get_running_loop()
        conn = VOICE_BRIDGE.register(client_id, ws, loop)
        try:
            while True:
                raw = await ws.receive_text()
                VOICE_BRIDGE.handle_incoming(client_id, raw)
        except WebSocketDisconnect:
            pass
        except Exception as e:
            log.warning("ws_voice_bridge (%s) error: %s", client_id, e)
        finally:
            VOICE_BRIDGE.unregister(client_id, conn)

    from starlette.routing import WebSocketRoute; asgi_app.router.routes.append(WebSocketRoute("/ws/voice-bridge", ws_voice_bridge))
    return asgi_app


def main() -> None:
    phone.start()
    starlette_app = _mount_voice_bridge(mcp.streamable_http_app())
    app = MultiTenantBearerAuth(starlette_app, registry, audit_fn=phone.audit)
    uvicorn.run(app, host=os.environ.get("HTTP_HOST", "0.0.0.0"), port=int(os.environ.get("HTTP_PORT", "8765")),
                log_level="warning")


if __name__ == "__main__":
    main()
