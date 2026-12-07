# NAS Docker 部署与语音引擎配置指南

本文档说明如何在极空间 NAS（或任意兼容的 Linux Docker 宿主机）上从零部署完整的多 Agent 电话与短信系统，包括核心网关 `modem-daemon`、GrokBot 桥接器 `grokbot-bridge` 以及本地语音服务 `asr-local` / `kokoro-gw`。

---

## 一、容器网络与目录规划

1. **复用既有 Docker 网络（关键坑点）**：
   - NAS 上运行大量容器时 Docker 默认 bridge 地址池容易耗尽。`modem-daemon` 直接加入 Hermes 所在的自定义网络 `hermer_hermes_net`（`docker-compose.yml` 中声明 `external: true`）。
   - 同网内的 `hermes`、`openmausbot` 等容器可直接使用容器 DNS `http://modem-daemon:8765/mcp` 互访；宿主机及同局域网设备走 `http://<NAS_LAN_IP>:18766/mcp`；远端设备走 Tailscale 私网 `http://<TAILSCALE_IP>:18766/mcp`。
   - **安全红线**：严禁将 `:18766` 端口通过反向代理暴露至公网！
2. **宿主机持久化目录约定**：
   - 将源码与持久化 `./data` 放在高速 NVMe 存储池（如 `/path/to/nas/Docker/modem-daemon/`），切勿把 `data/` 留在小容量系统盘上。
   - **特别注意**：若从其他容器内部运行 `docker compose`，相对路径卷会由宿主机 Docker Daemon 解析，务必确认宿主机真实路径映射正确。

---

## 二、部署 `modem-daemon` 核心网关

### 1. 准备配置与密钥文件

```bash
cd services/modem-daemon
mkdir -p data

# 1) 生成环境变量文件（权限 600）
cp .env.example .env
chmod 600 .env

# 2) 生成多租户客户端注册表（权限 600）
cp config/clients.example.yaml data/clients.yaml
chmod 600 data/clients.yaml

# 3) 生成热加载 IVR 路由表
cp config/ivr.example.yaml data/ivr.yaml
```

为四个 Agent 生成高熵 Bearer Token（并计算 SHA-256 存入 `data/clients.yaml`）：

```bash
python3 -c '
import secrets, hashlib
for name in ("hermes", "openclaw", "mausbot", "grokbot"):
    tok = f"mdm_{name}_" + secrets.token_urlsafe(32)
    h = hashlib.sha256(tok.encode()).hexdigest()
    print(f"{name:10s} token={tok}\n           sha256:{h}")
'
```

### 2. 检查 `.env` 关键参数

- `MODEM_DEVICE`：填 `ls -l /dev/serial/by-id/` 查到的 EC20 `-if02-port0` 完整路径。
- `BIND_IP`：填 NAS 内网 IP（如 `192.168.1.x`），不要用 `0.0.0.0`。
- `OWNER_NUMBER`：填机主手机号码（用于来电白名单与任务汇报）。
- `HERMES_API_TOKEN` / `OPENCLAW_GATEWAY_TOKEN` / `OPENMAUSBOT_TOKEN`：与 `data/ivr.yaml` 中 `token_env` 字段对应，用于 IVR 主动调用各 Agent 接口。

### 3. 构建并启动容器

```bash
docker compose up -d --build
docker logs -f modem-daemon
```

看到 `modem_ready`、信号强度 `+CSQ` 与 `+QCFG: "ims",0,1` 即表示硬件层初始化成功。

### 4. 配置串口看门狗（可选但推荐）

将 `watchdog.sh` 加入宿主机 `crontab`（只追加，不覆写已有任务）：

```bash
chmod +x /path/to/nas/Docker/modem-daemon/watchdog.sh
(crontab -l 2>/dev/null; echo "*/5 * * * * MODEM_DATA_DIR=/path/to/nas/Docker/modem-daemon /path/to/nas/Docker/modem-daemon/watchdog.sh") | crontab -
```

---

## 三、语音 AI 引擎配置矩阵（云端 / 本地自由切换）

`modem-daemon` 支持两套对话引擎（`TALK_ENGINE`）与多种 TTS/ASR 提供商组合，只需修改 `.env` 并执行 `docker compose up -d --force-recreate` 即可切换：

| 方案组合 | `.env` 核心参数 | 时延与效果 | 成本与适用场景 |
|---|---|---|---|
| **方案 1（当前推荐）：火山 SeedASR + Seed-TTS 2.0** | `TALK_ENGINE=pipeline`<br/>`TTS_ENGINE=volc`<br/>`VOLC_TTS_RESOURCE=seed-tts-2.0`<br/>`VOLC_TTS_VOICE=saturn_zh_female_keainvsheng_tob`<br/>`ASR_ENGINE=volc`<br/>`VOLC_ASR_RESOURCE=volc.seedasr.auc` | 流式按句切分，自然度极高，支持全部 4 个 Agent 自定义 IVR 后端 | 按量计费，稳定性好，适合日常多 Agent 路由 |
| **方案 2：豆包端到端全双工（Seeduplex）** | `TALK_ENGINE=seeduplex`<br/>`VOLC_API_KEY=<UUID>`<br/>`SEEDUPLEX_VOICE=zh_female_vv_jupiter_bigtts`<br/>`SEEDUPLEX_URL=wss://openspeech.bytedance.com/api/v3/duplex/realtime/dialogue` | 极低延迟（单 WebSocket 端到端语音理解与回复），原生级插话体验 | 需开通 `volc.speech.dialog` 资源；适合模组自带直连快聊 |
| **方案 3：全本地零成本（SenseVoice + Kokoro）** | `TALK_ENGINE=pipeline`<br/>`TTS_ENGINE=openai`<br/>`TTS_URL=http://kokoro-gw/v1/audio/speech`<br/>`TTS_MODEL=kokoro`<br/>`TTS_VOICE=zf_xiaobei`<br/>`ASR_ENGINE=local` | 完全脱离外网与云端额度，纯 NAS CPU 推理 | **零费用**，推荐作为云端额度耗尽时的主备兜底 |
| **方案 4：MiniMax TTS + 本地 Whisper/SenseVoice** | `TTS_URL=https://api.minimaxi.com/v1/t2a_v2`<br/>`TTS_MODEL=speech-02-turbo`<br/>`TTS_VOICE=female-shaonv`<br/>`ASR_ENGINE=local` | 中文口语自然，`t2a_v2` 分支专用适配 | 早期稳定方案 |

> **火山引擎两大常见避坑**：
> 1. **401 Unauthorized**：控制台列表中带时间戳的不是密文 Key，必须点“查看/复制”获取 **Secret UUID** 填入 `VOLC_API_KEY`。
> 2. **55000000 音色不匹配**：`seed-tts-2.0` 只能搭配 `saturn_*` 族音色；`zh_female_*_bigtts` 属于老版 `volc.service_type.10029`；`zh_female_vv_jupiter_bigtts` 仅用于 `seeduplex`。此外返回 JSON 中的 `code=20000000` 为成功码，切勿误判报错。

---

## 四、部署伴生服务

### 1. 部署 `grokbot-bridge`（GrokBot 语音 + 飞书桥接）

```bash
cd services/grokbot-bridge
cp .env.example .env && chmod 600 .env
# 填写 GROKBOT_WEBHOOK_URL、GROKBOT_WEBHOOK_SECRET、MODEM_WS_URL、MODEM_TOKEN 等
docker compose up -d --build
```

启动后可在 `modem-daemon` 的 `GET /ivr/status` 中确认 `"bridge_clients": ["grokbot"]`。

### 2. 部署 `asr-local` 与 `kokoro-gw`（本地语音基础设施）

- **`asr-local`**：将 `services/asr-local/asr_server.py` 挂载至包含 `sherpa-onnx`、`faster-whisper` 与 `ffmpeg` 的 Python 容器，共享 `modem-daemon/data/sensevoice` 模型目录并监听 `:18890`。
- **`kokoro-gw`**：启动 `kokoro-fastapi-cpu`（`:18880`），并用 `nginx:alpine` 加载 `services/kokoro-gw/default.conf` 加入 `hermer_hermes_net` 网络。

---

## 五、免拨号全链路冒烟测试（上线必检）

在正式发起真机拨号前，按顺序执行以下 4 步零打扰检查：

```bash
# 1. 健康检查（免鉴权）：确认 modem_connected=true 且 call 状态为 idle/ended
curl -s http://<NAS_LAN_IP>:18766/health

# 2. 模组与信号检查：确认 +CPIN: READY、+CSQ 正常、+QCFG: "ims",0,1
curl -s -H "Authorization: Bearer <ADMIN_TOKEN>" http://<NAS_LAN_IP>:18766/status

# 3. 逐个压测 IVR 后端路由（1=Hermes, 2=GrokBot, 3=MausBot, 4=OpenClaw），不拨电话
for k in 1 2 3 4; do
  curl -s -X POST -H "Authorization: Bearer <ADMIN_TOKEN>" \
    -H "Content-Type: application/json" \
    -d "{\"key\":\"$k\",\"text\":\"你好，只回复两个字：正常\"}" \
    http://<NAS_LAN_IP>:18766/ivr/test
  echo ""
done

# 4. Hermes 端到端校验脚本（--dry-run 仅测 MCP 握手 + /health + STT，绝不拨号）
python3 integrations/skills/phone-bot-calls-and-sms/scripts/phone_call_once.py --dry-run --out /tmp/dry_run.json
```
