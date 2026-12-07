---
name: nas-phone-voice-ops
description: 运维 NAS 电话卡语音链路与多端网关：TTS/ASR 排障、多端权限边界与变更验证。
version: 1.0.0
author: Hermes Agent
license: MIT
platforms: [linux]
metadata:
  hermes:
    tags: [phone, modem, tts, asr, ec20, uac, docker, nas]
    category: devops
    requires_toolsets: [terminal, file]
---

# NAS 电话卡语音链路运维

modem-daemon 用 EC20 模组打电话，语音由 TTS + ASR + USB 声卡（UAC）拼起来。
这个技能管**语音怎么进出通话**：选哪个 TTS、音频走哪条通路、没声音时先查什么。

只管 MCP 工具怎么挂到别的 agent 上的，用 `openmausbot-bot-operations` 的「给 bot 接入电话通道」。

## When to Use

- 电话接通了，但对方听不到声音 / 只有静音
- `say` / `converse` 报 TTS 错误：余额不足、`resource not granted`、`no Chinese built-in TTS`
- 要换语音引擎（MiniMax ↔ 本地 kokoro ↔ 火山 seeduplex）
- `listen` / `listen_turn` 返回空文本，ASR 没识别出来
- 改造或排查 `modem-daemon` 多端网关：流式对话/双步打断、通话中耳语、Webhook 持久化重试队列、Token 防爆破与 MCP 错误分层

## 布局

| 项 | 位置 |
|---|---|
| 宿主 compose 目录 | `/path/to/nas/Docker/modem-daemon/`（`.env`、`docker-compose.yml`、`app/`） |
| 容器 | `modem-daemon`，网络 `hermer_hermes_net`，内网 `modem-daemon:8765` / `<NAS_LAN_IP>:18766`，Tailscale 私网 `<TAILSCALE_IP>:18766` |
| TTS/ASR 配置 | 宿主目录下的 `.env`（`env_file` 注入，改完必须重建容器） |
| 语音代码 | `app/phone.py`（`_nas_tts` / `say` / Webhook 入队）、`app/talk.py`（流式 `converse` 主循环与耳语）、`app/seeduplex.py`（火山端到端）、`app/uac.py`（声卡读写与双步打断） |
| 网关与安全代码 | `app/server.py`（MCP 工具与错误分层、`/health`、`/webhooks/deliveries`）、`app/auth.py`（多租户 Token 防爆破 / SHA-256 / RBAC）、`app/webhooks.py`（SQLite 重试队列与防重放签名）、`app/httpkeep.py`（可取消 SSE 连接池） |
| 模组设备 | AT 口 `/dev/modem`；音频 `/dev/snd` 直通 |

## 多端共享与权限边界

物理仅 1 张 SIM 卡与 1 路 UAC 声卡，必须由单个 `modem-daemon` 容器独占 `/dev/modem` 与 `/dev/snd`：

- **就地演进，不另起硬件容器**：多平台共享通话/短信时在 `modem-daemon` 上做多租户网关改造，保留容器名与网络，避免中断 Hermes STT（`/v1/audio/transcriptions`）、Webhook（`http://hermes:8644/webhooks/task`）及宿主机 `watchdog.sh`。
- **复用既有 Docker 网络**：`docker-compose.yml` 沿用 `hermer_hermes_net`，严禁新建多余 bridge 子网（NAS Docker 地址池偏紧，易耗尽）。
- **网络入口分级**：局域网/同网容器走 `modem-daemon:8765` 或 `<NAS_LAN_IP>:18766`；跨机远端客户端（如 Grok Bot）只走 Tailscale 私网 `http://<TAILSCALE_IP>:18766/mcp`，**禁止暴露公网或挂公网反代**。
- **分端 RBAC 与机主优先**：
  - **Hermes（`admin`）**：开放全部 20 个工具，唯一拥有来电自动接听与机主语音任务（`answer_call`、`task_update`、`phone_tasks` 及管理员级 `hangup`）以及 `/webhooks/deliveries` 运维端点；接听或回电期间触发高优锁定，其他端外呼直接返回 `busy`。
  - **其他客户端（`client`，如 OpenClaw / OpenMausBot / Grok Bot）**：每端独立高熵 Bearer Token（支持 `sha256:<hex>` 哈希存储，`0600` 凭据配置），开放 17 个业务工具（含 `converse_whisper`），禁用 `answer_call`/`task_update`/`phone_tasks`；`hangup`/`converse_whisper` 及通话音频操作必须校验租约归属，并启用租约超时自动挂断防异常占线死锁。
- **v2.1 核心运行机制**：
  - **流式对话与双步打断**：`pipeline` 默认启用 `STREAM_LLM=1`（`app/talk.py`），按句切分送 TTS（缓冲并剥离 `[挂断]`/`[任务:...]` 等控制标签，保留在 `raw_text` 供动作解析）；用户打断时先经 `httpkeep.post_lines(..., cancel_cb_out)` 主动中止上游 SSE 连接再 `uac.flush()` 清未播缓冲，仅将真实已说片段写入 `msgs`/`transcript`。`_llm_stream` 捕获异常时必须先判 `cancel_event.is_set()` 直接返回，避免主动打断误触发非流式回退。
  - **通话中耳语干预**：异步会话支持 `converse_whisper(job_id, text)` 注入对方不可见的纠偏指令，下一轮自动拼入系统提示词（按 `call_lease_owner` 隔离）。
  - **持久化 Webhook 队列**：投递写入 `/data/phone.db` 的 `webhook_deliveries` 表，按 `target_key` 发送时动态解析密钥（DB 不落明文），同时附带防重放 `X-Webhook-Signature-V2`（`HMAC-SHA256("{timestamp}.{body}")`）、兼容旧头 `X-Webhook-Signature` 与幂等头 `X-Webhook-Delivery-Id`，强制 `allow_redirects=False` 防 3xx 泄露签名与 Bearer Token，默认指数退避 `(60, 300, 900, 3600, 21600)`s；支持 admin 查询 `GET /webhooks/deliveries` 与手动重试 `POST /webhooks/deliveries/{id}/retry`。
  - **Token 防爆破与 MCP 错误分层**：未知/禁用/越权 Token 统一返回 `401` 并按 IP 独立限流（`429`）；MCP 严格区分 JSON-RPC 2.0 协议错误与策略/业务拒绝（`CallToolResult(isError=True)` + `error_layer`）。

## 诊断顺序（先定位，再改配置）

按这个顺序走，每一步都能否掉一类原因，别跳步。

### 1. 通话到底接通了没有

```
call_status → state: active   # 才算接通
```

- `state: alerting` 一直不变 → 对端没接，不是音频问题。
- `end_reason: no_carrier` → 对端未接听/已挂断。**这行经常被误读成音频故障**，实际是没接通。
- `answered_at` 为 null → 从未接通，此时任何 `say` 都会报 `no active call`。
- 排查“呼入未打通”时，同时查 `modem_status`（确认信号 `CSQ`、SIM `READY`、VoLTE/IMS `+QCFG: "ims"`）与过滤心跳噪音的日志：`docker logs --since 2h modem-daemon 2>&1 | grep -vE 'PingRequest|Terminating session'`；若无 `RING` URC，说明来电未到达模组（拨错号、运营商侧拦截或 IMS 异常），非容器/音频故障。

### 2. 定位 TTS 走哪条分支

`app/phone.py` 的 `_nas_tts` 只按一个字符串分流：**`TTS_URL` 里有没有 `t2a_v2`**。

| `TTS_URL` | 走的路径 | 请求体 | 鉴权 |
|---|---|---|---|
| 含 `t2a_v2` | MiniMax 专用（JSON 回 hex audio） | `{model, text, voice_setting, audio_setting}` | `Bearer <TTS_API_KEY>` |
| 不含 `t2a_v2` | **任意 OpenAI 兼容** `/v1/audio/speech` | `{model, voice, input, response_format}` | 有 key 才带 `Bearer` |

所以「能不能换成别的 TTS」= 那个服务是否说 OpenAI 的 `/v1/audio/speech` 方言。
MiniMax 那条分支是硬编码的，别的厂商塞不进去。

### 3. 验声卡（排除硬件/通路）

```bash
docker exec modem-daemon arecord -l    # 应看到 card N: EC20CEHDLG
docker exec modem-daemon aplay -l      # EC20 也在 playback 列表
docker exec modem-daemon aplay -D plughw:<card>,0 /tmp/probe8k.wav   # rc=0 即通路通
```

`aplay` 返回 0 只证明「能往模组写 PCM」，不证明通话中对方听得到。
通话中的判定看 `say` 的返回值（见下）。

### 3.5 日志出现 `audio open error: Device or resource busy` → 查残留进程

EC20 的 UAC 声卡**支持全双工**（播放与录音可同时打开，已实测）。
所以 `busy` 几乎总是**上一次会话残留的 aplay / arecord 还占着设备**，不是硬件限制、
不是 ALSA 插件配错。别去写 `/etc/asound.conf` 的 dsnoop / asym 拆分——方向对不上，白费功夫。

```bash
# 镜像里没有 ps / fuser / curl，用 /proc 扫
# 宿主 kill 不了容器内 root 进程，必须进容器用 -u 0
docker exec -u 0 modem-daemon sh -c 'ls /proc | grep -E "^[0-9]+$" | while read p; do \
  c=$(tr "\0" " " </proc/$p/cmdline 2>/dev/null); \
  case "$c" in *aplay*|*arecord*) echo "$p $c";; esac; done'

docker exec -u 0 modem-daemon sh -c 'kill -9 <pid> ...'
```

设备状态在**宿主**看（容器内 `/proc/asound` 不存在）：

```bash
cat /proc/asound/card2/pcm0p/sub0/status   # playback
cat /proc/asound/card2/pcm0c/sub0/status   # capture
```

- `state: closed` → 干净，可以继续测。
- `state: RUNNING` 且 `owner_pid` 对应的 `/proc/<pid>` 已不存在 → **驱动态残留**，
  宿主和容器都 kill 不掉。只有重建容器能清：`docker compose up -d --force-recreate modem-daemon`。
- 判定「到底支不支持双工」的正确测法：先确认两个方向都 `closed`，再同进程起 aplay 与 arecord，
  两个都 `poll() is None` 即支持。设备不干净时测出来的结论一定是错的。
- 代码层防残留：修改 `app/uac.py` 停止播放/录音时，kill `aplay`/`arecord` 后必须调用 `wait(timeout=2)` 回收子进程，避免僵尸进程或声卡句柄滞留。

### 4. 通话中实测

```
call(number)  → state: active
say(text, engine="nas")
  → {ok: true, engine: "uac", played_s: 7.41, audio_s: 7.34, interrupted: false}
```

`engine: "uac"` + `played_s` 与 `audio_s` 接近 = 音频真的写进声卡了。
这时对方仍听不到，问题在运营商侧或对端，不在本机。

## 切到本地 kokoro（免费，不依赖外部额度）

TTS 报 `1008 insufficient balance` 时，别急着充值，先换本机 TTS。

```bash
# 1. kokoro 与 modem-daemon 不在同一网络时，先接进去
docker network connect hermer_hermes_net kokoro-gw
docker inspect kokoro-gw --format '{{range $k,$v := .NetworkSettings.Networks}}{{$k}}={{$v.IPAddress}} {{end}}'

# 2. 用容器 IP 验端点（不要用宿主 127.0.0.1:18881，端口只绑在 172.17.0.1）
docker exec modem-daemon sh -c 'python3 -c "import json,urllib.request; ..."'   # POST /v1/audio/speech
# 期望 HTTP 200 + 二进制 wav（magic: RIFF）

# 3. 改 .env（先备份，python 原地改，别整文件覆写）
# TTS_URL=http://kokoro-gw/v1/audio/speech
# TTS_MODEL=kokoro
# TTS_VOICE=zf_xiaobei
# TTS_API_KEY=          ← 置空，kokoro 不要 key

# 4. 重建（改 .env 不热加载）
cd /path/to/nas/Docker/modem-daemon
docker compose up -d --force-recreate modem-daemon

# 5. 读回确认容器内环境变量已换
docker exec modem-daemon sh -c 'env | grep ^TTS_'
```

- kokoro 必须和 modem-daemon 在同一自定义 docker 网络（`hermer_hermes_net`），优先用容器 DNS `http://kokoro-gw/v1/audio/speech` 而非硬编码容器 IP（容器重建会漂移）；写宿主 `127.0.0.1:18881` 会连不通。
- `TTS_VOICE` 用 kokoro 的音色名（如 `zf_xiaobei`），不是 MiniMax 的 `female-shaonv`。

## 火山豆包 / seeduplex

火山把语音能力拆成**至少三类独立计费资源**，一个 key 通常只开通其中几个，
resource id 用错一律 `45000030 resource not granted`：

| 能力 | resource id | 音色族 |
|---|---|---|
| 语音合成（老版） | `volc.service_type.10029` 等 | `zh_female_*_bigtts` |
| **语音合成 2.0** | `seed-tts-2.0` | **`saturn_*`**（如 `saturn_zh_female_keainvsheng_tob`） |
| 端到端实时对话 | `volc.speech.dialog` | `zh_female_vv_jupiter_bigtts` |

**音色必须与 resource 族配套**。`seed-tts-2.0` 配 `zh_female_vv_jupiter_bigtts` 会返回
`55000000 resource ID is mismatched with speaker related resource`——这是**配套错**，不是没开通。
逐条试 resource id 全 403 时才判定为未开通；有 55000000 就说明资源通了、只是音色选错。

判定方法与三套握手配方见 [references/volc-seeduplex-provider.md](references/volc-seeduplex-provider.md)。

要点：
- 先握手验资源，别先改配置。握手返回 `session.created` 才是开通了。
- `TALK_ENGINE=seeduplex` 才走火山端到端；默认 `pipeline` 走 `_nas_tts`。
- `seeduplex.py` 依赖 `websockets`，镜像默认没装。装完要**写进 Dockerfile / requirements**，
  否则容器重建即失效。
- **给 Hermes 等外部客户端提供火山 TTS 必须套 `/v1/audio/speech` 代理**：Hermes `tts.provider` 不支持火山原生 `tts/unidirectional` 协议，且 `modem-daemon` 本身不暴露 `/v1/audio/speech`（仅暴露 STT `/v1/audio/transcriptions`）；需先通过代理暴露 OpenAI 兼容 `/v1/audio/speech` 端点，再将 Hermes `tts.provider` 设为 `openai` 并配置 `base_url`。

## 修改源码与容器内验证

- **先在 NAS 暂存目录用同款镜像跑单测，再动生产目录**：服务依赖（`mcp`、`faster-whisper`、`pyserial`、`PyYAML`、`sherpa-onnx`、`alsa-utils`）全部在 `modem-daemon` 镜像内，不要在调用方容器反复试跑单元测试；把改好的源码与测试脚本同步到 NAS 临时目录后直接用 `docker run --rm -v <stage>:/stage <image> python /stage/<test>.py` 验证。
- **新增依赖固化进镜像**：任何新增 Python 包（如 `websockets`、`PyYAML`、`sherpa-onnx`）必须写进 `requirements.txt` 与 `Dockerfile`，禁止只在运行中容器 `pip install`。

## Pitfalls

| 现象 | 原因 | 处理 |
|---|---|---|
| 通话接通但对方听不到 | 先分清是 TTS 没出声还是根本没接通 | 查 `call_status` 的 `answered_at` 与 `end_reason`；`no_carrier` 是对端没接 |
| `say` 报 `no active call (state=alerting)` | 对端未接听 | 等接通再调 `say`，或用 `converse` 一次完成 |
| `MiniMax TTS error 1008: insufficient balance` | MiniMax 账户欠费 | 换本地 kokoro，不必充值 |
| `engine="module"` 报 `EC2x has no Chinese built-in TTS here` | EC20 模组内置 TTS 无中文 | 必须配 `TTS_URL` 走外部 TTS，模组内置只适合英文 |
| 改了 `.env` 但行为没变 | 无热加载 | `docker compose up -d --force-recreate` |
| 容器内 `curl: not found` | 镜像未带 curl/wget | 探针用 `python3 -c` + `urllib.request` |
| kokoro 端点连不通 | 用了宿主端口或没接入同一网络 | `docker network connect` 后优先用容器 DNS `http://kokoro-gw/v1/audio/speech`（容器 IP 重建会漂移） |
| 火山 TTS 一律 403 `45000030` | key 只开通了实时对话资源 | 去控制台单独开通语音合成，或改用 seeduplex |
| 火山返回 `55000000 resource ID is mismatched with speaker` | resource id 与音色不属于同一族 | `seed-tts-2.0` 必须配 `saturn_*` 音色，别配 `zh_female_*_bigtts` |
| 自己写的 TTS 客户端报 `Volc TTS error 20000000: OK` | **`20000000` 是成功码**，被当成错误码抛了 | 判定放行 `code in (0, None, 20000000)`；真正的错码是 45000030 / 55000000 |
| 换引擎后容器重建又失效 | 依赖/配置只改了运行态 | `pip install` 的包写进 Dockerfile，`.env` 才是持久的 |
| `audio open error: Device or resource busy` | 残留 aplay/arecord 占着设备（EC20 本身支持双工） | 扫 `/proc` 杀残留；驱动态残留只能重建容器。别改 asound.conf |
| 容器内 `kill` 报 `Operation not permitted` | 目标进程是容器内 root | `docker exec -u 0 modem-daemon sh -c 'kill -9 <pid>'` |
| `converse` 报 `MCP transport session expired ... outcome UNKNOWN` | 整通对话耗时超过 MCP 连接保持时间 | 先用 `call_status` 确认通话是否还在，别盲目重发；需改 `server.py` 为异步启动 |
| seeduplex 启动、麦克风有 rms，但日志无 `AI said` | 对话循环没推进（常见于 MCP 调用已超时） | 查 `docker logs modem-daemon` 找 `busy`/异常；先挂断重拨再试 |
| `converse` 调用把流撑断 | 参数或提示太长（一次塞大段 instructions/context） | `converse` 只传 `max_turns` 等最少参数，instructions 走人设；长内容分多次小调用 |
| 用户首 token 前打断却播出一整段非流式回复 | 主动关闭上游 SSE 连接抛异常，`_llm_stream` 未检查取消标志而误走非流式回退 | 给 `_llm_stream` 传 `cancel_event`，`except` 分支首行判 `cancel_event.is_set()` 直接 `return` |
| 调用方容器访问 `modem-daemon:8765` 报 `Could not resolve host` | 调用方不在 `hermer_hermes_net` 内，无法解析容器 DNS | 改走局域网入口 `http://<NAS_LAN_IP>:18766`（或将调用方接入同一网络） |
| Hermes 切火山 TTS 无原生项，或调 `modem-daemon` `/v1/audio/speech` 报 `404` | Hermes 原生不支持火山协议，且 `modem-daemon` 只暴露 STT（`/v1/audio/transcriptions`）未暴露 TTS | 先提供 OpenAI 兼容 `/v1/audio/speech` 代理转发 `seed-tts-2.0`，再将 Hermes `tts.provider` 设为 `openai` 配 `base_url` |

## 改完要报什么

- 换的是哪条分支（`TTS_URL` 是否含 `t2a_v2`），以及新引擎的端点与音色。
- 验证给**实际返回**：`say` 的 `engine` 与 `played_s`，或端点探测的 HTTP 码与字节数。
- 「本机能出声」与「对方听得到」是两件事，分开写；后者只能由人确认。
