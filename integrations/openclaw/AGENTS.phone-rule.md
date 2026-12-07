# OpenClaw（龙虾）实体电话与短信调用规范

## 路线 A（推荐生产规范）：通过 `agent-hub` 统一委派给 `hermes:phone`

- NAS 4G SIM 实体通话与短信硬件由 `hermes:phone` 独占协调。
- 凡需对外拨打电话、发短信或跟进通话任务，优先通过 `agent-hub` MCP 的：
  `hub_send_task(target_agent="hermes:phone", prompt=..., timeout_sec=180)`
  委派执行，并用 `hub_get_task` 轮询结果后再向用户汇报。
- 严禁失败后连续重拨骚扰被叫。

## 路线 B（直连模式）：通过 `phone` MCP 直接操作

- 当需要独立使用短信读取（`list_sms`）、状态查询（`modem_status` / `call_status`）或直拨控制时，可使用 `openclaw.json` 中配置的 `phone` Streamable-HTTP MCP（`client` 角色，受每小时限流与通话租约隔离保护）。
- 通话租约归属于 `openclaw`；若线路被 `hermes` 高优占用，会收到结构化 `LINE_BUSY` 提示，请等待后再试或转交 `hermes:phone`。
