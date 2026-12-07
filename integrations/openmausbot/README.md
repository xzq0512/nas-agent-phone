# MausBot（OpenMausBot）接入说明

OpenMausBot 通过**凭据隔离的本地 stdio MCP 代理**与**内置 SSE/HTTP 线程总线**实现与 NAS 电话系统的深度互通：

## 1. 打电话 / 发短信 / 收短信（出向 MCP 通道）

- **凭据隔离架构**：
  - 将真实的 `modem-daemon` URL 与 `mausbot` Bearer Token 存放在容器内 `/data/.nas-ops-vault/phone_credential.json`（参见 `phone_credential.example.json`，权限 `0600`），不暴露在前端配置的明文 env 中。
  - OpenMausBot 通过 Node 启动 `phone_proxy.cjs`，读取密钥库并代理为 `mcp-remote-proxy.js`，向 Bot 注入 17 个业务电话/短信 MCP 工具（`client` 角色）。
- **语音配套**：OpenMausBot 本身还对接 NAS 上的本地 `asr-local`（`:18890`）与 `kokoro-gw`（`:18881`），提供本地零成本语音能力。

## 2. 接电话（来电 IVR 按键 3）

- `openmausbot` 容器加入 `hermer_hermes_net` 网络后，`modem-daemon` 的 `OpenMausBotBackend` 通过 `POST http://openmausbot:8080/api/bots/<bot_id>/messages` 发送带语音风格约束的消息，并订阅 `GET http://openmausbot:8080/api/events` SSE 事件流。
- 实时抽取 `type=content.delta` 且 `streamKind=assistant_text` 的增量文本分段送往 TTS；遇到通话中打断（Barge-in）时自动调用 `POST /api/bots/<bot_id>/interrupt` 中止上游生成。
- 关键文件：`phone_proxy.cjs`、`phone_credential.example.json`、`../skills/phone-bot-calls-and-sms/`。
