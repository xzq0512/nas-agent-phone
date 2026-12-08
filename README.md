# NAS Agent Phone Gateway — 让主流 AI Agent 拥有真实手机号

> **打电话 · 接电话 · 发短信 · 收短信** —— 基于 **Quectel EC20（具体型号：`EC20CEHDLG`）USB 4G 语音模组**（直接插在电脑或 NAS 的 USB 接口上）构建的多租户智能通信网关，已完整打通 **GrokBot、Hermes Agent、OpenClaw（龙虾）、MausBot（OpenMausBot）** 四大主流 Agent 生态。

本仓库完整打包了部署在极空间 NAS 上的多 Agent 实体电话与短信网关源码、各 Agent 桥接适配器与技能（Skills）、脱敏配置模板，以及从硬件选型、容器部署到多端联通的完整工程方案。

---

## 一、四大主流 Agent 通信能力全景

通过统一的 `modem-daemon v2.1` 中枢，物理上仅有 **1 张实体 SIM 卡（`190****7546`，中国电信 VoLTE）** 与 **1 路 UAC USB 声卡**，逻辑上却可同时为四大 Agent 提供安全隔离、互不踩踏的实体电话与短信能力：

| Agent | 主动外呼（打电话） | 来电应答与按键路由（接电话） | 发短信 / 收短信 | 专属亮点与联通方式 |
|---|---|---|---|---|
| **GrokBot** | 通过 Tailscale 私网直连 `/mcp` 发起 `call` / `converse_start`，或经 `grokbot-bridge` 的 `voice_callback` 发起预加载播报 | **IVR 按键 `2`（默认路由）**：经 `grokbot-bridge` 反向 WebSocket（`/ws/voice-bridge`）与云端 GrokBot 实时通话 | 通过 Tailscale 私网 MCP 调用 `send_sms` / `list_sms` | **12 秒快慢双模 + 自动回拨**：快速指令直接通话播报；复杂长任务自动挂机后台执行，完成后自动 `/ivr/callback` 回拨机主并振铃预合成 `<100ms` 秒播 |
| **Hermes Agent** | 专职 `phone` profile 拥有 `admin` 权限（23 个完整 MCP 工具），支持同步 `converse`、异步 `converse_start` 及 `converse_whisper` 实时耳语纠偏 | **IVR 按键 `1`（及兜底路由）**：通过 `hermes_openai` SSE 直连 `http://hermes:8642/v1/chat/completions`；陌生来电由 `answer_call` 接听并转告 | Webhook（HMAC-SHA256 V2 签名）秒级推送新短信/未接来电；支持 `send_sms` / `list_sms` | **全栈主控与任务闭环**：唯一拥有 `answer_call`/`task_update` 权限；通话后自动写入 `hindsight` 记忆库并通过 `agent-hub` 推送紧急提醒；复用 `/v1/audio/transcriptions` 做 STT |
| **OpenClaw（龙虾）** | **双轨支持**：① **路线 A（推荐）**经 `agent-hub` 委派 `hermes:phone` 统一调度；② **路线 B** 经 `openclaw` 独立 Token 直连 Streamable HTTP MCP | **IVR 按键 `4`**：通过 `openclaw_openai` SSE 调用 `POST /v1/chat/completions`（带 `x-openclaw-agent-id: gm` 请求头） | 直连 `phone` MCP 调用 `send_sms` / `list_sms`（独立小时配额限流） | **防撞车协同**：通过 `AGENTS.md` 治理规范与 `modem-daemon` 租约仲裁结合，多龙虾节点不会并发抢占唯一物理信道 |
| **MausBot（OpenMausBot）** | 通过 `phone_proxy.cjs` 读取加密凭据库（`phone_credential.json`）拉起 stdio MCP 代理，调用 17 个业务工具 | **IVR 按键 `3`**：通过 `openmausbot` 适配器向 `/api/bots/{id}/messages` 发指令并订阅 `/api/events` SSE 增量流 | 通过 `phone_proxy.cjs` 调用 `send_sms` / `list_sms` | **凭据隔离 + 原生打断**：密钥不进前端/环境变量明文；支持通话中 Barge-in 触发 `/api/bots/{id}/interrupt`；配套 `asr-local` 与 `kokoro-gw` 本地语音服务 |

---

## 二、总体系统架构

```mermaid
flowchart TB
    Carrier["中国电信 VoLTE / 短信网络<br/>机主手机 181****9601 / 外部来电"] <-->|"4G LTE VoLTE + PDU SMS"| Modem["Quectel EC20-CE-HDLG USB 4G 模组<br/>SIM: 190****7546 | 独立 5V/2A+ 供电<br/>AT 串口: /dev/modem | UAC 声卡: /dev/snd"]

    Modem <-->|"AT 指令 + URC + 8kHz PCM 全双工"| Daemon["modem-daemon v2.1 (Docker :8765 -> :18766)<br/>串口独占 | UAC 流式音频 | DTMF IVR | 多租户 RBAC | 双轨 Opus 录音 | SQLite 持久化队列"]

    subgraph VoiceAI["语音 AI 双轨引擎"]
        direction LR
        Volc["云端优选<br/>火山 SeedASR + Seed-TTS 2.0<br/>或 豆包 Seeduplex 全双工实时语音"]
        Local["内网零成本备选<br/>asr-local (SenseVoice :18890)<br/>kokoro-gw (Kokoro TTS :18881)"]
    end

    Daemon <-->|"流式 ASR / TTS / WebSocket 全双工"| VoiceAI

    subgraph Agents["四大主流 AI Agent 接入面"]
        direction LR
        Hermes["Hermes Agent (admin)<br/>Docker 内网 MCP + Webhook + OpenAI SSE (按键 1)"]
        GrokBot["GrokBot (client)<br/>grokbot-bridge 反向 WS (按键 2/默认) + Tailscale MCP"]
        MausBot["MausBot (client)<br/>phone_proxy.cjs MCP + /api/events SSE (按键 3)"]
        OpenClaw["OpenClaw 龙虾 (client)<br/>Streamable HTTP MCP / agent-hub + OpenAI SSE (按键 4)"]
    end

    Daemon <-->|"MCP / REST / Webhook V2 / WS Bridge / SSE"| Agents
```

---

## 三、核心技术亮点

1. **硬件级全双工 UAC 音频与双轨实时对话**：
   - 从早期的 SIMCom A7670G（无实时音频通道、仅支持回合制文件放音录音）演进至 **Quectel EC20-CE-HDLG**，开启 `AT+QCFG="USBCFG"` UAC 声卡与 `AT+QPCMV=1,2` 通话语音路由，通过持久化 `aplay` / `arecord`（20ms 节拍环 + `<40ms` 打断清空）实现真正的低延迟全双工通话与随时打断（Barge-in）。
   - 同时支持 **分立流式管线（`TALK_ENGINE=pipeline`）** 与 **豆包端到端实时全双工语音（`TALK_ENGINE=seeduplex`，8kHz ↔ 16kHz/24kHz 纯 NumPy 残差重采样）** 热切换。
2. **来电 DTMF 按键 IVR 智能路由**：
   - 机主（白名单号码）来电自动摘机播报 3 音欢迎提示音与预缓存菜单音频，通过模组硬件 `AT+QTONEDET` + 软件 8kHz Goertzel 双保险识别按键：`1` 转 Hermes、`2`（默认）转 GrokBot、`3` 转 MausBot、`4` 转 OpenClaw。支持 `/data/ivr.yaml` 按 `mtime` 热更新与一键回滚。
3. **GrokBot 云边协同“快慢双模 + 自动回拨”闭环**：
   - 针对云端 Agent 执行复杂工具耗时较长（> 12 秒）的痛点，首创快慢双模机制：12 秒内出结果直接在当前通话实时播报；超时则自动先礼貌挂断并转入后台等待队列，待云端任务完成后自动调用 `/ivr/callback` 回拨机主，结合**振铃期 TTS 预合成缓存（`/data/tts_cache/`）**实现接通 `<100ms` 秒播汇报，并通过 `/audit/tail` 审计防止重复拨号。
4. **多租户安全模型与硬件防撞车仲裁**：
   - `clients.yaml` 支持 `sha256:` Token 哈希存储、按 IP 防爆破限流（`429`）、`admin`/`client` 分级 RBAC 工具白名单、按小时通话/短信配额、通话租约归属校验（`CALL_OWNED_BY_OTHER`）及超时自动挂断释放机制。
   - 对话中支持 `converse_whisper(job_id, text)` 向运行中的 AI 注入对方不可见的“耳语”纠偏指令。
5. **工程级可观测性与崩溃安全**：
   - **双轨立体声通话录音**：左声道记录远端来话、右声道按采集时钟对齐记录 AI 去话，通话结束异步转码为 24–32kbps 立体声 `.opus` + `.json` 元数据。
   - **持久化 Webhook 重试队列**：基于 SQLite 持久化投递状态，附带防重放 `X-Webhook-Signature-V2`（`HMAC-SHA256`）与指数退避重试，禁止 3xx 重定向防止密钥泄露。

---

## 四、硬件设备概览（Quectel EC20 / `EC20CEHDLG` USB 直插）

本项目使用的核心通信硬件为 **移远 Quectel EC20**，**具体型号为 `EC20CEHDLG`**（模组丝印 `EC20CEHDLG-128-SNNS`，MiniPCIe 转 USB-A 4G 语音棒形态）。使用时只需将 SIM 卡插入卡槽，再**将该 USB 设备直接插到电脑或 NAS 主机的 USB 接口上**即可工作（无需额外音频线，通话语音通过 USB UAC 免驱声卡直接传输）。

| 成品 USB 棒外观（直接插在电脑 / NAS USB 口） | 内部硬件（Quectel EC20 · `EC20CEHDLG`） |
| :---: | :---: |
| <img src="docs/images/quectel-ec20cehdlg-usb-dongle.jpg" width="380" alt="Quectel EC20CEHDLG USB 棒外观" /> | <img src="docs/images/quectel-ec20cehdlg-board.jpg" width="380" alt="Quectel EC20CEHDLG 内部主板" /> |

| 组件 | 生产配置 | 说明 |
|---|---|---|
| **宿主机** | 极空间 ZSpace NAS 或普通电脑（x86_64 Linux，局域网 `<NAS_LAN_IP>`） | 运行 Docker 栈与本地语音服务，提供 USB 接口 |
| **4G 语音模组** | **Quectel EC20（具体型号：`EC20CEHDLG`）**（USB ID `2c7c:0125`，支持 UAC 声卡与 VoLTE） | USB-A 直插电脑/NAS USB 口；替代早期原型 SIMCom A7670G（无实时音频） |
| **SIM 卡与网络** | 中国电信 4G 实体卡（`190****7546`），已开通 VoLTE / IMS | 必须开启 `AT+QCFG="ims",1` 才能在电信 4G 下正常语音通话 |
| **供电保障（关键）** | 带独立电源适配器的 **有源 USB Hub（5V/2A 以上）** 或粗短线直连 | 4G 射频起流峰值电流约 2A，普通 USB 2.0 口（0.5A）极易掉线重启（boot-loop） |
| **设备直通节点** | AT 串口：`/dev/serial/by-id/...-if02-port0` → `/dev/modem`<br/>UAC 声卡：`/dev/snd`（ALSA `EC20CEHDLG`） | 由 `modem-daemon` 独占，禁止其他进程直接打开串口 |

---

## 五、仓库目录结构

```text
nas-agent-phone/
├── README.md                               # 项目总览与快速入口
├── .gitignore                              # 屏蔽 .env、真实凭据、录音、数据库与模型文件
├── docs/                                   # 完整中文技术文档
│   ├── architecture.md                     # 总体架构、模块分层与核心调用时序图
│   ├── hardware-guide.md                   # 硬件选型对比、EC20 UAC 配置与供电排障手册
│   ├── deployment-guide.md                 # NAS Docker 部署、语音引擎配置与冒烟测试指南
│   ├── agent-integration.md                # GrokBot / Hermes / OpenClaw / MausBot 联通详解
│   ├── api-and-mcp-reference.md            # 23 个 MCP 工具、HTTP API、WS Bridge 与 Webhook 规范
│   └── hardware-references/
│       └── a7670-vs-ec20-at-notes.md       # EC20 与 A7670 常用 AT 指令对比速查
├── services/                               # 核心服务端与伴生容器源码
│   ├── modem-daemon/                       # 多租户 SIM 语音/短信网关核心源码（v2.1）
│   │   ├── app/                            # 15 个核心 Python 模块（server/phone/talk/uac/seeduplex/ivr/backends/...）
│   │   ├── config/                         # clients.example.yaml / ivr.example.yaml 模板
│   │   ├── tests/                          # fake_modem.py 伪终端模拟器与 test_recorder.py 单测
│   │   ├── Dockerfile / docker-compose.yml / .env.example / requirements.txt / watchdog.sh
│   ├── grokbot-bridge/                     # GrokBot 云边桥接中枢（含反向 WS 语音桥 + 飞书通道）
│   ├── asr-local/                          # 本地 SenseVoice / faster-whisper ASR HTTP 服务
│   └── kokoro-gw/                          # 本地 Kokoro TTS OpenAI 兼容 Nginx 网关
└── integrations/                           # 各主流 Agent 接入适配、配置模板与 Skills
    ├── hermes/                             # Hermes phone profile 配置与 SOUL.md 模板
    ├── openclaw/                           # OpenClaw MCP 配置与 agent-hub 委派规范
    ├── openmausbot/                        # MausBot 凭据隔离代理 phone_proxy.cjs 与凭据模板
    ├── grokbot/                            # GrokBot Tailscale 私网 MCP 接入指南
    └── skills/                             # 3 套生产级运维与通话技能（含脚本与技术参考）
        ├── phone-bot-calls-and-sms/
        ├── nas-phone-voice-ops/
        └── modem-daemon-ops/
```

---

## 六、快速开始

1. **准备硬件与环境**：确认 Quectel EC20 已接入独立供电 USB Hub，宿主机能看到 `/dev/serial/by-id/*-if02-port0` 与 `aplay -l` 中的 `EC20CEHDLG` 声卡（详见 [docs/hardware-guide.md](docs/hardware-guide.md)）。
2. **部署 `modem-daemon`**：
   ```bash
   cd services/modem-daemon
   cp .env.example .env && chmod 600 .env
   cp config/clients.example.yaml data/clients.yaml && chmod 600 data/clients.yaml
   cp config/ivr.example.yaml data/ivr.yaml
   # 按需修改 .env 中的 MODEM_DEVICE、BIND_IP、语音引擎密钥与各 Agent Token
   docker compose up -d --build
   ```
3. **验证服务与 IVR 路由（免拨号）**：
   ```bash
   curl -s http://<NAS_LAN_IP>:18766/health
   curl -s -H "Authorization: Bearer <ADMIN_TOKEN>" http://<NAS_LAN_IP>:18766/status
   curl -s -X POST -H "Authorization: Bearer <ADMIN_TOKEN>" \
     -H "Content-Type: application/json" -d '{"key":"1","text":"测试"}' \
     http://<NAS_LAN_IP>:18766/ivr/test
   ```
4. **按需接入四大 Agent**：参考 [docs/agent-integration.md](docs/agent-integration.md) 与 `integrations/` 下对应目录配置即可。

### 5. AI Agent 一键自动部署提示词（推荐）

如果你正在使用支持终端与 Docker 操作的 AI Agent（如 Claude Code、Codex、Hermes、OpenClaw 等），可将本仓库克隆到目标宿主机（NAS 或 Linux 电脑），并直接把下面这段提示词发给 AI Agent 让它全自动完成部署与联调：

> ```text
> 请根据当前仓库的文档与脚本，帮我在这台机器上自动部署并打通「NAS Agent Phone Gateway（Quectel EC20 / EC20CEHDLG USB 4G 语音短信网关）」。
>
> 请严格按以下步骤执行并逐步汇报结果：
> 1. 硬件与设备检查：
>    - 运行 `lsusb` 确认已插入 Quectel EC20（`2c7c:0125`，型号 EC20CEHDLG）；
>    - 检查 `/dev/serial/by-id/` 找到 `-if02-port0` 的 AT 控制串口路径；
>    - 运行 `aplay -l` 与 `arecord -l` 确认已识别免驱 UAC 声卡（如 `EC20CEHDLG`）。
>    - 若缺少设备节点，立即停止并提示我检查 USB 插口或独立供电。
> 2. 生成配置与多租户凭据（禁止将真实密钥写入仓库跟踪文件）：
>    - 阅读 `docs/deployment-guide.md` 与 `services/modem-daemon/`；
>    - 复制 `.env.example` 为 `.env`（`chmod 600`），复制 `config/clients.example.yaml` 为 `data/clients.yaml`（`chmod 600`），复制 `config/ivr.example.yaml` 为 `data/ivr.yaml`；
>    - 为我生成高熵随机 Token 及其 `sha256:` 摘要填入 `data/clients.yaml`（保留各 Agent 的 RBAC 权限与配额）；
>    - 向我询问必需的未知参数（如本机内网 IP、机主手机号、语音引擎方案：火山引擎 / 豆包 Seeduplex / 本地 SenseVoice+Kokoro、以及需接入的 Agent）。
> 3. 构建并启动服务：
>    - 确认 Docker 网络（复用已有网络或创建 `hermer_hermes_net`）并检查端口 `18766` 是否空闲；
>    - 启动 `services/modem-daemon`（`docker compose up -d --build`），按需启动 `grokbot-bridge`、`asr-local`、`kokoro-gw`；
>    - 将 `watchdog.sh` 追加配置到宿主机 `crontab`（只追加，不覆盖现有定时任务）。
> 4. 免拨号全链路冒烟验证（不要私自外呼真机）：
>    - 验证 `GET /health` 返回 `modem_connected: true`；
>    - 验证 `GET /status` 显示 `+CPIN: READY`、`+CSQ` 信号正常且 VoLTE IMS（`+QCFG: "ims",0,1`）已注册；
>    - 视情况通过 `POST /ivr/test` 验证已接入的 Agent 路由连通性。
> 5. 接入我的主流 Agent：
>    - 根据 `docs/agent-integration.md` 与 `integrations/` 目录，帮我接入我指定的 Agent（GrokBot / Hermes Agent / OpenClaw / MausBot），输出最终接入配置摘要与测试指令。
> ```

---

## 七、隐私与脱敏声明

本仓库在打包发布前已执行全量脱敏与安全审计：
- 所有个人手机号（如机主号码 `181****9601`、模组卡号 `190****7546`、测试联系人号码）、真实姓名、NAS 账号路径、Tailscale/局域网真实 IP、域名、Bearer Token、API Key、Webhook Secret、飞书 Wiki Space ID 及 Bot UUID 均已掩码或替换为占位符。
- 所有真实 `.env`、运行态 `clients.yaml` / `ivr.yaml`、`phone.db` 数据库、通话录音文件与历史 `.bak*` 备份文件均已排除在仓库之外。
