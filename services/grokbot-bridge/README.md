# Grokbot-bridge (v2.0)

NAS 上的 **GrokBot 多通道统一桥接中枢**。采用可插拔 `ChannelAdapter` + `BridgeHub` 架构，统一承载电话语音与飞书消息两类通道与云端 GrokBot 之间的双向事件、工具调用与异步自动回拨。

## 架构目录

```text
app/
├── main.py                  # 统一入口：组装 BridgeHub、注册通道并启动网关
├── core/
│   ├── logging_setup.py     # 全局日志脱敏过滤（自动屏蔽密钥与 token）
│   ├── webhook.py           # GrokBot 云端 Webhook 连接池保活与重试分发
│   ├── registry.py          # ChannelAdapter 抽象接口与 BridgeHub 工具路由总线
│   └── util.py              # 公共工具函数
├── channels/
│   ├── feishu/              # 通道 1：飞书 IM 长连接 + 飞书知识库（Wiki/Docx/图片块）桥
│   └── voice/               # 通道 2：NAS 电话语音（modem-daemon）快慢双模 + 自动回拨桥
└── gateway/
    └── http_mcp.py          # 统一 HTTP REST + MCP JSON-RPC 服务端（:8765 -> 宿主 18770）
```

## 电话语音通道（`voice`）核心机制

1. **反向 WebSocket 接入**：主动建连至 `modem-daemon` 的 `/ws/voice-bridge`，穿透 NAS 与云端代理之间的连接方向限制，支持 `ping/pong` 保活与 `cancel` 实时打断。
2. **快慢双模闭环**：
   - **快响应（≤ 12s）**：GrokBot 在 `VOICE_FAST_TIMEOUT_S` 内调用 `feishu_reply` 返回结果，语音桥立即将文本清洗（去除 Markdown/代码/URL）后返回 `delta` 帧，在当前通话中实时播报。
   - **慢任务异步挂机 + 自动回拨**：超时后返回 `deferred` 帧，通话礼貌挂断并转入 30 分钟有效期的后台等待队列；当 GrokBot 完成工具链调用并回传结果时，语音桥通过 `POST /ivr/callback` 自动回拨机主，结合振铃期 TTS 预合成实现接通 `<100ms` 秒播汇报。
3. **防重复回拨保护**：触发回拨前自动查询 `modem-daemon` 的 `/audit/tail`，若检测到 GrokBot 已自行调用 `call` 工具则跳过重复回拨。

## 部署运行

```bash
cp .env.example .env
chmod 600 .env
# 填入 MODEM_WS_URL、MODEM_TOKEN、GROKBOT_WEBHOOK_URL 等配置
docker compose up -d --build
docker logs -f grokbot-bridge
```
