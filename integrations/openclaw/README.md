# OpenClaw（龙虾）接入说明

OpenClaw 在本架构中支持**双向通话与短信能力**：

1. **接电话（来电 IVR 按键 4）**：
   - 在 `openclaw.json` 中启用 `gateway.http.endpoints.chatCompletions.enabled: true`。
   - `modem-daemon` 的 `ivr.yaml` 中按键 `"4"` 配置 `kind: "openclaw_openai"`，指向 `http://<NAS_LAN_IP>:18789/v1/chat/completions`，并通过 `x-openclaw-agent-id: gm` 与 `user: phone-openclaw-gm` 锁定专属会话与智能体。
   - 语音识别、打断（Barge-in）、TTS 合成与双轨录音全部由 `modem-daemon` 本地管线完成。
2. **打电话 / 发短信 / 查短信**：
   - **路线 A（多 Agent 协同）**：通过 `agent-hub` 委派 `hermes:phone` 统一调度硬件，避免多 Agent 并发抢占唯一 SIM 卡（见 `AGENTS.phone-rule.md`）。
   - **路线 B（MCP 直连）**：在 `openclaw.json` 配置 `phone` Streamable-HTTP MCP（见 `openclaw.mcp.example.json`），使用专属 `openclaw` Bearer Token 直接调用 `call` / `converse_start` / `send_sms` / `list_sms`。
