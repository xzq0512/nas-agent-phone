# 主流 Agent 联通方案详解（GrokBot / Hermes / OpenClaw / MausBot）

本系统的核心设计目标，是让不同部署形态、不同协议栈的 AI Agent（无论是本地容器还是远端云端 Agent）都能**无痛拥有真实手机号的打电话、接电话、发短信、收短信能力**，并保留各自的记忆（Memory）、人设（SOUL）与工具生态。

---

## 一、总览：四大 Agent 接入架构对照

| Agent | 部署位置 | 主动外呼 / 发短信协议 | 来电语音对话（接电话）协议 | 短信 / 来电事件感知 |
|---|---|---|---|---|
| **GrokBot** | 云端 + NAS `grokbot-bridge` | Tailscale 私网 MCP + `voice_callback` | **反向 WebSocket**（`/ws/voice-bridge`，IVR 按键 `2` / 默认） | `list_sms` / `wait_events` + 语音快慢双模自动回拨 |
| **Hermes Agent** | NAS 同网容器（`hermer_hermes_net`） | 内网 MCP（`admin` 角色，23 全工具） | **OpenAI SSE**（`hermes_openai`，IVR 按键 `1`）+ `answer_call` | **Webhook V2 主动推送** + `hindsight` 沉淀 + `agent-hub` 提醒 |
| **OpenClaw（龙虾）** | NAS 宿主机/容器（`:18789`） | **路线 A** `agent-hub` 委派 `hermes:phone`；**路线 B** 直连 MCP | **OpenAI SSE**（`openclaw_openai`，IVR 按键 `4`） | 直连 `list_sms` / `wait_events` 或经 `hermes:phone` 转告 |
| **MausBot（OpenMausBot）** | NAS 容器（`:8080`） | `phone_proxy.cjs` 凭据隔离 stdio MCP | **HTTP + SSE**（`openmausbot`，IVR 按键 `3`）+ `/interrupt` | 通过 `phone_proxy.cjs` 调 `list_sms` / `wait_events` |

---

## 二、GrokBot 联通方案（反向 WS + 快慢双模自动回拨 + Tailscale MCP）

GrokBot 运行在云端，无法像内网容器一样被 NAS 直接访问，同时其执行复杂飞书/调研工具耗时往往超过 12 秒。为此设计了专门的 **`grokbot-bridge`**（通道 `voice`）：

### 1. 来电接听（IVR 按键 `2` 与默认路由）
- `grokbot-bridge` 启动后自动向 `modem-daemon` 发起反向 WebSocket 长连接（`ws://<NAS_LAN_IP>:18766/ws/voice-bridge`，带 `grokbot` Bearer Token）。
- 机主来电按 `2`（或未按键超时默认路由）后，每轮语音识别结果封装为 `turn` 帧下发给 `grokbot-bridge`，再转推至云端 `GROKBOT_WEBHOOK_URL`（附带合成 `message_id: voice_msg_<req_id>`）。
- 提示词要求 GrokBot 使用 `feishu_reply(message_id="voice_msg_...", content=...)` 返回纯口语中文。

### 2. 12 秒快慢双模与异步自动回拨
- **快窗口（≤ 12 秒）**：GrokBot 快速回复时，`grokbot-bridge` 拦截 `feishu_reply` 调用，正则剥离 Markdown/代码块/URL 后通过 WS `delta` 帧实时回传，`modem-daemon` 立刻播报给通话中的机主。
- **慢任务挂机 + 自动回拨（> 12 秒）**：若任务需要多步工具耗时较长，12 秒到达后 `grokbot-bridge` 自动下发 `deferred` 帧，使 `modem-daemon` 播报礼貌提示语并先行挂断释放线路；同时将该请求转入 30 分钟有效期的 `_deferred` 队列。
- 待 GrokBot 真正完成任务并调用 `feishu_reply` 时，`grokbot-bridge` 等待 3 秒让模组彻底回到 `idle` 状态，检查 `/audit/tail` 确认 GrokBot 未自行外呼后，调用 **`POST /ivr/callback`**。`modem-daemon` 在拨号振铃期同步把开场白预合成为 8kHz PCM，机主一接听 `<100ms` 秒播结果，并继续保持对话以便追问。

### 3. 主动外呼与收发短信（Tailscale 私网 MCP）
- 云端 GrokBot 节点通过 Tailscale 私网地址 `http://<TAILSCALE_IP>:18766/mcp` 直连 `modem-daemon`（`client` 角色，每小时上限 8 通电话 / 10 条短信），直接调用 `call`、`converse_start`、`send_sms`、`list_sms`。
- 若 GrokBot 在语音桥接面板也接入了 `grokbot-bridge` 的 MCP（`:18770/mcp`），还可以直接调用 `voice_callback` 发起带预加载语音的回拨。

---

## 三、Hermes Agent 联通方案（全权限主控 + 电话任务闭环）

Hermes 是整套系统的**硬件主控与兜底总管**，拥有专属档案 `profile: phone`（配置文件位于 `integrations/hermes/`）：

1. **专属通话助理 Profile（`phone`）**：
   - 使用低延迟模型（如 `deepseek-flash`）并关闭深度思考（`agent.reasoning_effort: none`），保证口语问答节奏紧凑。
   - 只挂载必需 MCP（`phone`、`hindsight`、`agent-hub` 等），避免过多无关工具撑爆上下文。
   - **人设规范（`SOUL.example.md`）**：明确“先调用工具办完事再简短汇报”、“禁止自动回复短信”、“异常不重复重拨骚扰”、“每次处理完写入 `hindsight` 长期记忆，紧急事项经 `agent-hub` 推给主控助理”。
2. **来电与短信事件主动推送（Webhook V2）**：
   - `modem-daemon` 将陌生来电（`incoming_call`）、未接来电（`missed_call`）及新短信（`sms_received`）以 HMAC-SHA256 V2 签名推送到 `http://hermes:8644/p/phone/webhooks/phone`，由 Hermes 唤醒 `phone` profile 处理并通过微信/消息渠道转告机主（验证码单独提取一行）。
3. **IVR 按键 `1` 与语音通道复用**：
   - 当机主来电按 `1` 或目标 Agent 健康检查失败回落时，`modem-daemon` 通过 `OpenAICompatBackend` 请求 `http://hermes:8642/v1/chat/completions`（SSE 流式），复用 Hermes 的主记忆与工具集。
   - Hermes 自身的语音识别（STT）也直接指向 `http://modem-daemon:8765/v1/audio/transcriptions`，复用本地 SenseVoice/Whisper 算力。
4. **长耗时电话任务回拨（`TaskHub`）**：
   - 对话中触发长任务时，经 `http://hermes:8644/p/task/webhooks/task` 派发给 Hermes 主 Agent，执行完毕后调用 `task_update(task_id, status, result)`，由 `modem-daemon` 自动发起回拨汇报或追问 `need_input`。

---

## 四、OpenClaw（龙虾）联通方案（双轨协同 + OpenAI SSE）

OpenClaw 在企业/个人多智能体场景下常包含多个并行 Agent（如 `gm`、`sre`），本方案同时提供两条接入路径：

1. **接电话（IVR 按键 `4`）**：
   - 在 `openclaw.json` 中打开 OpenAI 兼容端点：`gateway.http.endpoints.chatCompletions.enabled: true`。
   - `modem-daemon` 的 `ivr.yaml` 路由 `"4"` 配置 `kind: "openclaw_openai"`，请求 `http://<NAS_LAN_IP>:18789/v1/chat/completions`，并携带自定义请求头 `x-openclaw-agent-id: gm` 与 `user: phone-openclaw-gm`，将电话对话精确绑定到指定龙虾 Agent 的上下文中。
2. **打电话 / 发短信（路线 A 委派 + 路线 B 直连）**：
   - **路线 A（生产首选，`AGENTS.phone-rule.md`）**：龙虾 Agent 通过 `agent-hub` 的 `hub_send_task(target_agent="hermes:phone", ...)` 将外呼/发短信需求统一委派给 `hermes:phone` 串行执行并轮询 `hub_get_task`，彻底避免多只龙虾并发抢占唯一 4G SIM 卡。
   - **路线 B（MCP 直连）**：在 `openclaw.json` 配置 `phone` Streamable-HTTP MCP（`http://<NAS_LAN_IP>:18766/mcp`，使用独立 `openclaw` Bearer Token），可直接调用 `list_sms` 查收短信、查询 `modem_status` 或在线路空闲时直接外呼。

---

## 五、MausBot（OpenMausBot）联通方案（凭据隔离代理 + SSE 实时打断）

MausBot 基于 Node.js 构建，对安全凭据与流式事件有特定规范：

1. **打电话 / 发短信 / 查短信（凭据隔离 `phone_proxy.cjs`）**：
   - 为避免将 `modem-daemon` 的 Bearer Token 暴露在可被界面/日志读取的常规配置里，将真实 URL 与 Token 写入隔离目录 `/data/.nas-ops-vault/phone_credential.json`。
   - MausBot 通过 stdio 方式拉起 `integrations/openmausbot/phone_proxy.cjs`，由该脚本读取密钥库并桥接官方 `mcp-remote-proxy.js`，向 MausBot 暴露 `client` 权限的 17 个电话/短信工具。
2. **接电话（IVR 按键 `3`）**：
   - 将 `openmausbot` 容器加入 `hermer_hermes_net` 网络后，`modem-daemon` 的 `OpenMausBotBackend`：
     - 先建立 `GET http://openmausbot:8080/api/events` SSE 监听，按 `threadId` 过滤属于电话会话的事件；
     - 再 `POST http://openmausbot:8080/api/bots/{bot_id}/messages` 发送带语音风格约束的消息；
     - 实时消费 `content.delta`（`streamKind == "assistant_text"`）分段送 TTS 播报；
     - 当机主在电话中开口插话（Barge-in）时，立刻调用 `POST /api/bots/{bot_id}/interrupt` 打断 MausBot 当前回合。
3. **本地语音生态共享**：MausBot 的语音收发同步接入同在 NAS 上的 `asr-local`（`:18890/v1/asr`）与 `kokoro-gw`（`:18881/v1/audio/speech`）。

---

## 六、扩展更多 Agent（如 Codex / WorkBuddy / 自研 Agent）

任何支持 **Streamable-HTTP MCP** 或 **OpenAI `/v1/chat/completions` SSE** 或 **反向 WebSocket** 的新 Agent，只需 3 步即可接入：
1. 在 `services/modem-daemon/data/clients.yaml` 新增一条 `client` 凭据（生成高熵 Token 与 `sha256:` 摘要）并配置每小时限额；
2. 若需拨出电话/发短信，配置该 Agent 连接 `http://<NAS_LAN_IP>:18766/mcp`（或跨网走 `<TAILSCALE_IP>`）；
3. 若需接听来电，在 `data/ivr.yaml` 新增一个按键路由（`openai_compat` 或 `grokbot_bridge` 反向 WS 协议），无需重启 `modem-daemon` 即可热加载生效。
