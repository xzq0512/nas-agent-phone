# Hermes Agent 接入说明

Hermes 在本架构中担任**实体电话与短信主控（`admin` 角色）**，具备完整 23 个 MCP 工具权限与唯一的来电自动接听/任务协调权。

## 接入能力矩阵

| 场景 | 实现方式 |
|---|---|
| 打电话 / 发短信 | `profile: phone` 连接 `http://modem-daemon:8765/mcp`，调用 `call` / `converse` / `converse_start` / `send_sms` |
| 接电话（IVR 按键 1） | 机主来电按 1 或超时回退至 `hermes_openai`（`POST http://hermes:8642/v1/chat/completions` SSE），复用同一套本地语音流 |
| 陌生来电 / 新短信推送 | `modem-daemon` 通过 `WEBHOOK_URL=http://hermes:8644/p/phone/webhooks/phone`（HMAC-SHA256 V2 签名）唤醒 `phone` profile 处理并转告机主 |
| 电话任务异步回调 | 语音中触发长耗时任务 → `http://hermes:8644/p/task/webhooks/task` → 执行后调 `task_update` 触发 `modem-daemon` 回拨汇报 |
| STT 复用 | Hermes 自身语音消息识别复用 `http://<NAS_LAN_IP>:18766/v1/audio/transcriptions` |

## 关键文件

- `config.phone.example.yaml`：`phone` profile 与主配置 Webhook 路由模板
- `SOUL.example.md`：通话助理人设、护栏与 `hindsight`/`agent-hub` 闭环规范
- `../skills/`：三套完整运维与故障排查技能（`phone-bot-calls-and-sms`、`nas-phone-voice-ops`、`modem-daemon-ops`）
