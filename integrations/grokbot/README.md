# GrokBot 接入说明

GrokBot 在本系统中拥有最完整的**云边协同双向语音与异步自动回拨体验**（对应来电 IVR **按键 2** 与**默认按键**）：

## 能力全景

1. **接电话（默认路由 / 按键 2）**：
   - NAS 上的 `grokbot-bridge` 通过反向 WebSocket（`ws://<NAS_LAN_IP>:18766/ws/voice-bridge`）常驻连接 `modem-daemon`，无需 NAS 主动穿透云端防火墙。
   - 机主来电时，语音指令实时转发至云端 `GROKBOT_WEBHOOK_URL`。
2. **12 秒快慢双模 + 自动回拨**：
   - **快速回复（≤ 12s）**：GrokBot 快速完成回答并在当前通话中直接播报，支持多轮对话与打断。
   - **长耗时后台执行 + 自动回拨（> 12s）**：若任务涉及复杂检索、飞书知识库或 NAS 运维，超过 12 秒后 `grokbot-bridge` 自动下发 `deferred` 帧礼貌挂断当前通话，同时在后台保留 30 分钟上下文等待队列。待 GrokBot 完成任务调用 `feishu_reply` 时，自动调用 `POST /ivr/callback` 回拨机主，并在振铃阶段预合成开场白 PCM，接通后 `<100ms` 秒播汇报结果。
3. **打电话 / 发短信 / 查短信**：
   - GrokBot 可通过 Tailscale 私网直连 `http://<TAILSCALE_IP>:18766/mcp` 调用 `call`、`converse_start`、`send_sms`、`list_sms`，也可通过 `grokbot-bridge` 暴露的 `voice_callback` MCP 工具发起带预加载开场白的回拨。

详细配置参见 `tailscale-mcp-setup.md` 与 `../../services/grokbot-bridge/README.md`。
