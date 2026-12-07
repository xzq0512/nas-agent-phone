# 系统架构与核心时序设计

本文档详细拆解 `modem-daemon v2.1` 及周边伴生服务（`grokbot-bridge`、`asr-local`、`kokoro-gw`）的内部模块分层、数据流转以及多 Agent 协作时的关键时序。

---

## 一、`modem-daemon` 分层模块设计

`services/modem-daemon/app/` 由 15 个职责单一的 Python 模块构成，遵循「硬件独占向下收敛、多租户策略向上隔离」的设计原则：

| 层级 | 模块文件 | 核心职责 |
|---|---|---|
| **协议与认证层** | `server.py` | FastMCP Streamable HTTP（`/mcp`）+ Starlette REST/WebSocket（`/ws/voice-bridge`）入口；暴露 23 个 MCP 工具与 REST 端点，执行三层错误隔离（协议错 vs `CallToolResult(isError=True)` 策略/业务错）。 |
| | `auth.py` | 多租户客户端注册表（热加载 `clients.yaml`）、`sha256:` Bearer Token 校验、按 IP 防爆破限流（`429`）、`admin`/`client` RBAC 工具白名单。 |
| **硬件抽象层** | `modem.py` | **唯一独占 `/dev/modem` 串口**：串口命令串行化锁、URC 异步分发（含 `RING`、`+CLIP`、`+CMTI`、`+QTONEDET` 等）、掉线 5 秒自动重连与重初始化。 |
| | `uac.py` | **EC20 UAC 实时音频引擎**：全通话周期持久化 `arecord`（capture）与 `aplay`（playback），20ms 固定节拍环喂数据（空闲期补零防 xrun），支持 `<40ms` 内存队列清空打断（Barge-in）。 |
| | `dtmf.py` | 硬件 `+QTONEDET` URC + 8kHz PCM Goertzel 软件双模 DTMF 按键检测。 |
| **通话与短信业务层** | `phone.py` | 通话状态机（`idle → dialing → alerting → incoming → active → ended`）、多端通话租约仲裁与超时自动释放、PDU 中文长短信编解码（国内 11 位自动补 `+86`）、URC + 定时 `AT+CMGL` 双路收信、TTS 文本合成与音频上行。 |
| | `tts_cache.py` | 内存 + 磁盘（`/data/tts_cache/*.pcm`）双级 TTS 预合成缓存，支撑振铃期预热与接通 `<100ms` 秒播。 |
| | `recorder.py` | **方案 A 进程内双轨立体声录音**：L 声道录对端来话（主时钟）、R 声道对齐录 AI 去话，崩溃安全定期刷新 WAV 头，挂机后异步 `ffmpeg` 转码为立体声 `.opus` + `.json` 元数据。 |
| **对话与智能路由层** | `talk.py` | 低延迟对话编排器：`TALK_ENGINE=pipeline` 时执行「流式 ASR/VAD → 流式 LLM（按句切分 + 剥离 `[挂断]`/`[任务:...]` 标签）→ 流式 TTS → UAC 播报」，支持可取消上游 SSE 连接（`httpkeep.py`）实现双步打断，以及通话中 `converse_whisper` 实时耳语注入。 |
| | `seeduplex.py` | `TALK_ENGINE=seeduplex` 豆包端到端实时全双工语音桥（WebSocket Realtime），内置 8kHz→16kHz 线性插值升采样与 24kHz→8kHz 三点平滑残差降采样。 |
| | `httpkeep.py` | 长连接 SSE HTTP 池与主动取消回调，确保打断时立刻掐断上游 LLM Token 流。 |
| | `ivr.py` | 读取 `/data/ivr.yaml`（`mtime` 热加载），处理白名单来电欢迎音、DTMF 按键分流、健康探针兜底与 `/ivr/callback` 主动回拨。 |
| | `backends.py` | 可插拔 `VoiceBackend` 抽象：`OpenAICompatBackend`（Hermes / OpenClaw）、`OpenMausBotBackend`（HTTP + SSE + `/interrupt`）、`GrokBotBridgeBackend`（反向 WebSocket `VOICE_BRIDGE` 注册表）。 |
| **异步事件与任务层** | `webhooks.py` | SQLite 持久化 Webhook 投递队列，动态解析目标密钥、强制禁用 3xx 重定向、附加 `X-Webhook-Signature-V2` 与 `X-Webhook-Delivery-Id`、指数退避重试。 |
| | `tasks.py` | 机主语音任务调度中心（`TaskHub`），将电话中交代的长任务转送 Hermes `task` Webhook 并在 `task_update` 回报时自动触发外呼通知机主。 |

---

## 二、核心业务时序图

### 1. 机主来电 IVR 多 Agent 分流（按键 1 / 2 / 3 / 4）

```mermaid
sequenceDiagram
    autonumber
    participant Owner as 机主手机 (181****9601)
    participant EC20 as Quectel EC20 (AT+UAC)
    participant IVR as modem-daemon (ivr.py)
    participant Agent as 目标 Agent (Hermes/GrokBot/MausBot/OpenClaw)

    Owner->>EC20: 拨打 SIM 卡号码 190****7546
    EC20-->>IVR: URC: RING +CLIP (181****9601)
    IVR->>IVR: 命中 allowed_numbers 白名单，抢占高优通话租约
    IVR->>EC20: ATA 接听 + AT+QPCMV=1,2 开启 UAC 音频 + AT+QTONEDET=1
    IVR->>EC20: 播报 3 音欢迎提示 + 预缓存 IVR 菜单 PCM
    Owner->>EC20: 按下 DTMF 按键（1/2/3/4）或超时走默认 2
    EC20-->>IVR: +QTONEDET / Goertzel 识别按键，立即打断菜单播报
    IVR->>EC20: AT+QTONEDET=0 防止通话人声误触发
    IVR->>Agent: health_check (1.5s 快速探针，失败则回落按键 1)
    loop 多轮流式全双工语音对话（支持随时 Barge-in 打断）
        Owner->>EC20: 语音说话
        EC20-->>IVR: UAC 8kHz Capture -> VAD 断句 -> ASR 转写文字
        IVR->>Agent: VoiceBackend.stream_reply(text, history)
        Note over IVR: 超过 2.5s 未出首句自动播报垫片/保活语
        Agent-->>IVR: 流式增量文本
        IVR->>EC20: 按句清洗 Markdown -> TTS -> UAC 8kHz Playback
    end
    Owner->>EC20: 道别或挂断
    EC20-->>IVR: NO CARRIER
    IVR->>IVR: AT+QPCMV=0，停止双轨录音并异步转码 Opus
```

### 2. GrokBot 12 秒快慢双模与异步自动回拨

```mermaid
sequenceDiagram
    autonumber
    participant Owner as 机主
    participant Daemon as modem-daemon
    participant Bridge as grokbot-bridge (voice/bridge.py)
    participant Grok as 云端 GrokBot

    Owner->>Daemon: 通话中发出语音指令（按键 2）
    Daemon->>Bridge: WS 发送 turn 帧（fast_timeout_s=12.0）
    Bridge->>Grok: POST GROKBOT_WEBHOOK_URL (带 voice_msg_<id>)
    alt 12 秒内 GrokBot 调用 feishu_reply 返回
        Grok-->>Bridge: POST /mcp (feishu_reply)
        Bridge-->>Daemon: WS 返回 delta 帧（已清洗口语文本）+ done
        Daemon-->>Owner: 当前通话内实时语音播报
    else 超过 12 秒（复杂工具/长耗时任务）
        Bridge-->>Daemon: WS 返回 deferred 帧，请求转入 _deferred 队列（30 分钟有效）
        Daemon-->>Owner: 播报 defer_text 并礼貌挂断电话
        Note over Grok: 后台继续执行飞书/检索/运维等长耗时任务...
        Grok-->>Bridge: 任务完成，调用 feishu_reply(message_id=voice_msg_<id>)
        Bridge->>Daemon: 查 /audit/tail 防重后，POST /ivr/callback (含 opening)
        Daemon->>Daemon: 振铃期同步预合成 opening 为 8kHz PCM
        Daemon->>Owner: 拨打机主号码
        Owner->>Daemon: 接听电话
        Daemon-->>Owner: <100ms 秒播汇报结果，并无缝进入后续追问对话
    end
```

### 3. 多 Agent 外呼并发与租约仲裁

```mermaid
sequenceDiagram
    autonumber
    participant OC as OpenClaw (client)
    participant HM as Hermes (admin)
    participant Daemon as modem-daemon (phone.py)

    OC->>Daemon: POST /mcp call(number) (Bearer <OPENCLAW_TOKEN>)
    Daemon->>Daemon: auth.py 校验 client 角色与每小时外呼配额
    Daemon->>Daemon: 授予 call_owner="openclaw" 租约（含超时自动释放）
    HM->>Daemon: 此时尝试发起外呼 call(...)
    Daemon-->>HM: 返回 CallToolResult(isError=True, error_code="LINE_BUSY", call_owner="openclaw")
    Note over Daemon: 若此时有来自 181****9601 的来电或 Hermes answer_call，可按主控策略接管
    OC->>Daemon: converse_start(...) -> 返回 job_id
    OC->>Daemon: converse_whisper(job_id, "改约明天下午三点")
    Daemon-->>OC: 下一轮对话自动注入耳语纠偏指令
    OC->>Daemon: hangup()（仅校验通过的租约所有者或 admin 可挂断）
```

---

## 三、关键设计取舍说明

1. **为什么由 `modem-daemon` 独占硬件，而不是每个 Agent 自己挂串口或用 Asterisk？**
   - USB 模组同一时刻只允许一个进程读写 AT 口，且 EC20 的 UAC 声卡仅支持单进程持有。统一收口到 `modem-daemon` 后，既能提供 MCP/REST/WS 多种协议，又避免了早期探索 Asterisk + `chan_quectel` 时多一层服务栈带来的高复杂度与短信 PDU Bug。
2. **为什么选反向 WebSocket 连接 `grokbot-bridge`？**
   - GrokBot 核心运行在云端，而 `grokbot-bridge` 与 `modem-daemon` 同处 NAS 内网（或经 Tailscale 互通）。由 `grokbot-bridge` 主动建连 `/ws/voice-bridge`，使 `modem-daemon` 无需关心远端云代理地址变化，同时保留流式 `delta` 与 `cancel` 打断能力。
3. **为什么保留 `OpenClaw` 的 `agent-hub` 委派规范（路线 A）？**
   - 当存在多个 OpenClaw 子智能体（如 `gm`、`sre`）或与 Hermes 并行工作时，通过 `agent-hub` 委派 `hermes:phone` 串行排队处理对外拨号，能最大限度减少“前一个刚挂断后一个立刻抢线”造成的运营商侧异常。
