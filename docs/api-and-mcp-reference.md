# MCP 工具与 HTTP / WebSocket / Webhook 接口参考

本文档完整列出 `modem-daemon v2.1` 对外暴露的 **23 个 MCP 工具**、**HTTP REST 端点**、**反向 WebSocket 协议**与 **Webhook V2 签名校验规范**。

---

## 一、权限角色与 MCP 错误分层

### 1. RBAC 角色矩阵
- **`admin`（仅限 Hermes 主控）**：开放全部 **23 个 MCP 工具**，拥有唯一的来电接听权（`answer_call`）、任务回报权（`task_update` / `phone_tasks`）、任意通话强行挂断权、AT 诊断权（`/at`）及 Webhook 运维权（`/webhooks/deliveries`）。
- **`client`（OpenClaw / MausBot / GrokBot）**：开放 **20 个业务工具**（禁用 `answer_call`、`task_update`、`phone_tasks`），受独立的每小时外呼/短信配额限制；`hangup`、`converse_whisper`、`say` 等通话操作必须匹配当前通话租约归属（`call_owner`），否则拒绝并返回 `CALL_OWNED_BY_OTHER`。

### 2. 三层错误模型
- **Layer 1（传输鉴权）**：无效、未知或禁用 Token 统一返回 HTTP `401`；触发单 IP 防爆破阈值返回 `429`。
- **Layer 2（JSON-RPC 2.0 协议错）**：解析失败（`-32700`）、方法不存在（`-32601`）、参数错（`-32602`）。
- **Layer 3（策略/业务拒绝）**：返回标准 MCP `CallToolResult(isError=True)`，内容 JSON 包含 `error_layer`（`"policy"` | `"business"`）、`error_code`（如 `FORBIDDEN`、`RATE_LIMITED`、`LINE_BUSY`、`CALL_OWNED_BY_OTHER`）与 `call_owner`。

---

## 二、23 个 MCP 工具一览（`POST /mcp`）

| 分类 | 工具名 | 权限 | 核心参数与说明 |
|---|---|---|---|
| **通话控制** | `call` | `all` | `number, wait_answer_s=45, preload_text=""`：发起外呼；支持在振铃期后台预合成 `preload_text` 实现接通秒播。 |
| | `answer_call` | `admin` | `preload_text=""`：接听当前来电，支持预热开场白。 |
| | `hangup` | `all*` | 挂断当前通话（`client` 仅可挂断归属自己的通话）。 |
| | `call_status` | `all` | 查询当前通话状态（`idle`/`dialing`/`alerting`/`incoming`/`active`/`ended`）、租约归属与录音路径。 |
| | `send_dtmf` | `all*` | `keys`（`0-9 * # A-D`）：在通话中发送按键音。 |
| **多轮智能对话** | `converse` | `all*` | `instructions, opening, max_turns=10, hangup_at_end=True, preload_text=""`：同步执行整通多轮对话直到结束并返回完整 `transcript`。 |
| | `converse_start` | `all*` | 同上参数，**异步启动**立即返回 `job_id` 与 `call_id`，避免长通话触发 MCP 客户端超时。 |
| | `converse_status` | `all*` | `job_id`：查询异步通话任务状态（`running`/`done`/`stopped`/`error`）与对话记录。 |
| | `converse_stop` | `all*` | `job_id, hangup=True`：中止异步通话任务并可选挂断电话。 |
| | `converse_whisper` | `all*` | `job_id, text`：向进行中的通话注入**对端不可见的耳语纠偏指令**，AI 下一轮立即按此执行。 |
| **原子语音操作** | `preload_tts` | `all` | `text, wait=False`：将文本提前合成为 8kHz PCM 存入内存与 `/data/tts_cache/`。 |
| | `say` | `all*` | `text, engine="auto"`：通话中单句语音播报（`nas` 外部 TTS / `module` 模组内置 / `auto`）。 |
| | `play_audio` | `all*` | `url`：下载音频并转码播放给对方（单段 90 秒内）。 |
| | `listen` | `all*` | `seconds=8, transcribe=True`：固定时长录音并识别文字。 |
| | `listen_turn` | `all*` | `max_s=15, start_timeout_s=6, ack=""`：带 VAD 断句的低延迟单轮听取（检测到约 0.8s 静音立即返回）。 |
| **短信收发** | `send_sms` | `all` | `to, text`：PDU 模式发送中英文短信（国内 11 位自动补 `+86`，长短信自动拆分）。 |
| | `list_sms` | `all` | `direction="in", since_id=0, limit=20`：查询短信记录（`in` / `out` / `all`）。 |
| **事件与状态** | `wait_events` | `all` | `since_id=0, wait_s=30`：长轮询获取来电、接通、挂断、新短信、任务完成等事件。 |
| | `modem_status` | `all` | 返回串口连接状态、模组型号、UAC 声卡名、当前语音引擎、信号 `+CSQ`、运营商、SIM 与 VoLTE IMS 注册状态。 |
| **双轨录音** | `list_recordings` | `all` | `limit=20, number=""`：列出立体声通话录音（最新在前），可按号码过滤。 |
| | `get_recording` | `all` | `call_id`：获取录音元数据（起止时间、时长、`transcript`、`sha256`、下载路径）。 |
| **任务调度** | `task_update` | `admin` | `task_id, status, result`：Hermes 回报电话中交代的异步任务状态（触发自动回拨）。 |
| | `phone_tasks` | `admin` | `limit=10`：列出最近的电话异步任务队列。 |

> 注：标注 `all*` 的通话操作在存在活跃通话时受租约归属校验保护。

---

## 三、HTTP REST 接口一览

除 `GET /health` 外，其余接口均需请求头 `Authorization: Bearer <CLIENT_TOKEN>`。

| 方法与路径 | 权限 | 说明 |
|---|---|---|
| `GET /health` | 免鉴权 | 存活探针，返回 `gateway_version`、`modem_connected`、`call` 状态、`call_owner` 与 Webhook 统计。 |
| `GET /whoami` | 任意已认证端 | 查看当前 Token 对应的 `client_id`、角色及配额信息。 |
| `GET /status` | 任意已认证端 | 完整模组、声卡、TTS 缓存、VoLTE IMS 与当前通话状态。 |
| `GET /audit/tail?limit=50` | 分级 | `admin` 可查全局审计或按 `client_id` 过滤；`client` 仅可查看自身操作审计。 |
| `POST /sms` / `GET /sms` | 按工具权限 | REST 方式发送或查询短信。 |
| `GET /events?since_id=0&wait_s=30` | 任意已认证端 | REST 长轮询事件流。 |
| `POST /v1/audio/transcriptions` | `allow_stt=true` | OpenAI 兼容本地 STT 端点（供 Hermes 等直接复用本地语音模型）。 |
| `GET /recordings` & `/recordings/{path}` | 任意已认证端 | 查询与下载双轨 `.opus` / `.wav` / `.json` 录音文件。 |
| `GET /ivr/status` / `POST /ivr/reload` | `all` / `admin` | 查看 IVR 状态与在线 `bridge_clients`，或手动热重载 `ivr.yaml`。 |
| `POST /ivr/test` | `admin` | 免拨号端到端测试指定按键路由（`{"key":"2","text":"你好"}`）。 |
| `POST /ivr/callback` | `admin` + `grokbot` | 发起带振铃期开场白预合成的自动回拨，接通 `<100ms` 秒播并继续多轮对话。 |
| `GET /webhooks/deliveries` & `POST .../retry` | `admin` | 查看 SQLite Webhook 持久化投递队列与手动触发失败重投。 |
| `GET /at?cmd=...` | `admin` | 只读 AT 诊断查询（严格白名单正则限制，如 `ATI`、`AT+CSQ?` 等）。 |

---

## 四、反向 WebSocket 语音桥协议（`/ws/voice-bridge`）

远端桥接客户端（如 `grokbot-bridge`）使用 Bearer Token 建连 `ws://<NAS_LAN_IP>:18766/ws/voice-bridge?client_id=grokbot`：

- **心跳保活**：服务端按需发送 `{"type":"ping","id":"<8位hex>"}`，客户端回复 `{"type":"pong","id":"..."}`。
- **语音回合下发（服务端 → 桥接器）**：
  ```json
  {
    "type": "turn",
    "req_id": "a1b2c3d4e5f6",
    "call_id": "67dd4ce3a6aa",
    "caller": "181****9601",
    "text": "帮我查一下今天下午的会议安排",
    "fast_timeout_s": 12.0,
    "history": [{"role": "user", "content": "..."}]
  }
  ```
- **桥接器响应帧（桥接器 → 服务端）**：
  - `{"type": "delta", "req_id": "...", "text": "..."}`：流式或快窗口回复文本片段。
  - `{"type": "deferred", "req_id": "..."}`：快窗口超时，通知 `modem-daemon` 播报挂机转后台提示语并挂断当前通话，后续由桥接器异步调 `POST /ivr/callback` 回拨。
  - `{"type": "done", "req_id": "..."}` / `{"type": "error", "req_id": "...", "error": "..."}`：本轮结束。
- **打断通知（服务端 → 桥接器）**：通话中对端插话或提前挂断时发送 `{"type": "cancel", "req_id": "..."}`。

---

## 五、Webhook 事件与 HMAC-SHA256 V2 验签

`modem-daemon` 发送 Webhook 时同时附带幂等头 `X-Webhook-Delivery-Id`、时间戳 `X-Webhook-Timestamp` 与防重放签名头 `X-Webhook-Signature-V2`（格式 `t=<unix_ts>,v1=<hex>`）：

```python
import hmac, hashlib, time

def verify_webhook_v2(secret: str, header_v2: str, body: bytes, max_skew_s: int = 300) -> bool:
    parts = dict(item.split("=", 1) for item in header_v2.split(",") if "=" in item)
    ts = parts.get("t", "")
    sig = parts.get("v1", "")
    if not ts.isdigit() or abs(time.time() - int(ts)) > max_skew_s:
        return False
    msg = ts.encode("utf-8") + b"." + body
    expected = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, sig)
```
