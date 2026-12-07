# GrokBot 远端（Tailscale 私网）接入 MCP 外呼/短信指南

GrokBot 部署在独立节点或云端环境时，通过 **Tailscale 私网** 直接接入 NAS `modem-daemon` 的 MCP 接口（禁止将 `18766` 暴露到公网）。

## 1. 网络与鉴权准备

1. 在 NAS 与 GrokBot 宿主机安装并登录同一个 Tailscale Tailnet，获取 NAS 的 Tailscale IP（记为 `<TAILSCALE_IP>`，如 `100.x.y.z`）。
2. 在 NAS `modem-daemon/data/clients.yaml` 中确认已启用 `grokbot` 客户端（`role: client`，限流 `max_calls_per_hour: 8`、`max_sms_per_hour: 10`）。
3. 确认 `modem-daemon` 监听或可经 Tailscale 访问 `http://<TAILSCALE_IP>:18766/mcp`。

## 2. MCP 客户端配置（Streamable HTTP）

```json
{
  "mcpServers": {
    "nas-phone": {
      "url": "http://<TAILSCALE_IP>:18766/mcp",
      "transport": "streamable-http",
      "headers": {
        "Authorization": "Bearer <REDACTED_GROKBOT_MODEM_TOKEN>"
      }
    }
  }
}
```

## 3. 防重复回拨约定

- 当 GrokBot 通过 `grokbot-bridge` 接听来电并触发异步任务时，只需完成任务后调用 `feishu_reply`，`grokbot-bridge` 会自动触发 `/ivr/callback` 回拨机主。
- 若 GrokBot 主动调用了 `call` 工具给机主回电话汇报，应在最终回复末尾附带标记 `[CALLED_BACK]`，或者依赖 `grokbot-bridge` 的 `/audit/tail` 去重审计保护，避免连续拨打两次电话。
