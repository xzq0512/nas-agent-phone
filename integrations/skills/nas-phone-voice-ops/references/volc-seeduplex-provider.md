# 火山引擎豆包语音：资源开通判定与 seeduplex 接入

火山把语音能力拆成多个**独立计费资源**，每个资源有自己的 resource id。
一个 API Key 通常只被授权其中几个。拿未授权的 resource id 去请求，统一返回：

```
HTTP 403
{"header":{"code":45000030,"message":"[resource_id=X] requested resource not granted"}}
```

`45000030` = **该 key 没开通这个服务**，不是 key 无效、不是签名错、不是网络问题。
key 无效是 401，参数错是别的 code。

## 两个不同的东西，别混

| 能力 | 接口 | resource id 示例 | 用途 |
|---|---|---|---|
| 语音合成（单向，一次性出音频） | `https://openspeech.bytedance.com/api/v3/tts/unidirectional` | `volc.service_type.10029`、`seed-tts-2.0` | 把文字念出来 |
| 端到端实时对话 | `wss://openspeech.bytedance.com/api/v3/duplex/realtime/dialogue` | `volc.speech.dialog` | 听+理解+说，一个 WebSocket 全包 |

开通了后者不等于开通前者。反过来也一样。

### resource id 与音色必须同族

同一句话（`text`）配不同 resource id + 音色，返回码含义完全不同：

| 返回 | 含义 |
|---|---|
| `403 / 45000030` | 该 resource 没开通 |
| `55000000 resource ID is mismatched with speaker related resource` | **资源通了，音色不属于该族** |
| `200` + `{"code":0,"data":"UklGR..."}` | 成功（`UklGR` = base64 后的 `RIFF`） |

音色族对应关系：

- `seed-tts-2.0`（语音合成 2.0）→ **`saturn_*`**，实测可用 `saturn_zh_female_keainvsheng_tob`
- `zh_female_*_bigtts` / `zh_female_*_moon_bigtts` → 老版 `volc.service_type.10029` 那类
- `zh_female_vv_jupiter_bigtts` → 端到端对话（seeduplex），**不能**拿去请求 TTS

排查顺序：先看 code。看到 `55000000` 就只换音色，别再去试别的 resource id 或重开通服务。

### 响应是 chunked JSON 流，不是单个 JSON

`/api/v3/tts/unidirectional` 返回**多行 JSON**，每行一个对象，`data` 字段是 base64 音频片段。
直接 `json.loads(r.read())` 会抛 `JSONDecodeError`——要逐行解析再拼：

```python
raw = urllib.request.urlopen(req, timeout=60).read()
out = []
for line in raw.split(b"\n"):
    line = line.strip()
    if not line:
        continue
    obj = json.loads(line)
    code = obj.get("code")
    if code not in (0, None, 20000000):      # 20000000 也是成功码
        raise RuntimeError(f"Volc TTS {code}: {obj.get('message')}")
    if obj.get("data"):
        out.append(base64.b64decode(obj["data"]))
audio = b"".join(out)                        # 实测一句短句约 12 块 / 71 KB
```

## 判定：先握手，别先改配置

### 验 TTS 合成资源

```python
import json, urllib.request, uuid, os
KEY = os.environ["VOLC_API_KEY"]
url = "https://openspeech.bytedance.com/api/v3/tts/unidirectional"
body = json.dumps({"user": {"uid": "probe"}, "req_params": {
    "text": "测试", "speaker": "zh_female_vv_jupiter_bigtts",
    "audio_params": {"format": "wav", "sample_rate": 8000}}}).encode()
req = urllib.request.Request(url, data=body, method="POST")
req.add_header("Content-Type", "application/json")
req.add_header("X-Api-Key", KEY)
req.add_header("X-Api-Resource-Id", "volc.service_type.10029")
req.add_header("X-Api-Request-Id", str(uuid.uuid4()))
# 200 + 二进制音频 = 已开通；403 45000030 = 未开通
```

值得逐个试的 resource id（全部 403 即该类服务整体未开通）：
`volc.service_type.10029`、`volc.tts_async.default`、`volc.megatts.default`、`seed-tts-2.0`。

注意 `tts/create`（音频生成 1.0，音效/配音）与 `tts/unidirectional`（语音合成）是**两个接口**，
`tts/create` 的参数是 `text_prompt` + `references`，拿去合成朗读会报参数错。
文档里的「音频生成」不等于「语音合成」，别按同一份文档的字段去调另一个端点。

### 验端到端对话资源（seeduplex）

只建会话、不涉及通话，最快判定：

```python
import asyncio, os, json, websockets

async def main():
    url = os.environ.get("SEEDUPLEX_URL",
        "wss://openspeech.bytedance.com/api/v3/duplex/realtime/dialogue")
    async with websockets.connect(url,
            additional_headers={"X-Api-Key": os.environ["VOLC_API_KEY"]},
            ping_interval=15, ping_timeout=10, max_size=10*1024*1024) as ws:
        await ws.send(json.dumps({"type": "session.create", "session": {
            "model": "1.2.6.1", "instructions": "测试",
            "audio": {
                "input":  {"format": {"type": "pcm", "rate": 16000}},
                "output": {"format": {"type": "pcm_s16le", "rate": 8000},
                           "voice": "zh_female_vv_jupiter_bigtts",
                           "speed": 0, "loudness": 0}}}}))
        print(await asyncio.wait_for(ws.recv(), timeout=20))

asyncio.run(main())
```

返回 `{"type":"session.created","session":{"id":"..."}}` = 资源已开通。
连接直接被拒/报错 = 未开通或无权限。

### 验「真的能出声」：发文本、收音频

握手成功只证明会话能建。要证明能合成，得发一句文本并数回来的音频字节：

```python
# 在 session.created 之后
await ws.send(json.dumps({"type": "speech_text_buffer.commit",
                          "text": "你好，请用一句话介绍你自己"}))
# 然后统计 response.output_audio.delta 里的 base64 解码字节
```

- 事件名是 `speech_text_buffer.commit`。发 `input_text` 会得到
  `{"type":"error","error":{"code":"45000000","message":"unknown event name:input_text"}}`。
- 收到 `response.output_audio.started / .delta / .done` 且累计 PCM 字节 > 0（实测约 41 KB）
  = 端到端语音真的可用。
- 这条路径**不需要通话、不需要 UAC 声卡**，可单独跑，是排「没声音」最快的一道分水岭：
  它通了就是本地声卡/残留进程的问题，它不通才是资源或协议问题。

### seeduplex 事件协议（`app/seeduplex.py` 已实现，改代码时对齐）

| 方向 | 事件 |
|---|---|
| 上行 | `session.create` → `speech_text_buffer.commit`（文本） / `input_audio_buffer.append`（音频） → `session.close` |
| 下行 | `conversation.item.input_audio_transcription.started`（对方开口，触发打断） / `.completed`（带 `transcript`） |
| 下行 | `response.output_text.delta` / `.done`；`response.output_audio.started` / `.delta`（base64 24 kHz PCM）/ `.done` |
| 下行 | `response.function_call_arguments.done`（工具调用，含 `call_id`、`name`） |

下行音频是 **24 kHz**，要降到 8 kHz 才能进 EC20（`Downsampler24kTo8k`）；上行麦克风是 16 kHz
（`Upsampler8kTo16k`）。两个重采样器都不能省。

## 在 modem-daemon 里启用 seeduplex

`app/seeduplex.py` 已经实现完整流程（听→理解→说，含 8k↔16k 重采样）。

### 1. 装依赖

```bash
docker exec modem-daemon sh -c 'pip install websockets'
```

`seeduplex.py` 顶部 `import websockets`，镜像默认不带。
**临时 `pip install` 会在容器重建后丢失**——要持久就得写进
`Dockerfile`（`RUN pip install websockets`）或 requirements，再 `docker compose build`。

注意两件事：
- `docker compose up -d --force-recreate` **不重建镜像**，只重建容器。依赖没进镜像时，
  重建容器反而把临时装的包弄丢了。先 `docker compose build modem-daemon`，再 up。
- 改 `app/*.py` 也一样：`COPY app/ /app/` 在构建阶段执行，不 build 就不生效。
- 容器内**没有 `ps` / `fuser` / `curl` / `wget` / `python3` 之外的探测工具**，
  探针一律用 `python3 -c` 或 `/proc` 扫，别调系统工具。

### 2. 改 .env

```ini
TALK_ENGINE=seeduplex
VOLC_API_KEY=<key>
SEEDUPLEX_VOICE=zh_female_vv_jupiter_bigtts
SEEDUPLEX_URL=wss://openspeech.bytedance.com/api/v3/duplex/realtime/dialogue
```

`TALK_ENGINE` 默认 `pipeline`（走 `_nas_tts` 的 TTS 分支）。
只有 `seeduplex` 且 `VOLC_API_KEY` 非空且 `self.p.uac` 为真时才走火山（见 `app/talk.py` 的 `converse` 入口判断）。

### 3. 重建并验证

```bash
cd /path/to/nas/Docker/modem-daemon
docker compose up -d --force-recreate modem-daemon
docker exec modem-daemon sh -c 'env | grep -E "TALK_ENGINE|SEEDUPLEX"'
```

### 两条路的取舍

| | seeduplex | pipeline（TTS + ASR 拼接） |
|---|---|---|
| 延迟 | 低（一个 WS 连接） | 高（识别→思考→合成三段） |
| 自然度 | 高 | 取决于 TTS 音色 |
| 额外费用 | 实时对话资源计费 | TTS 按字数 |
| 前提 | 该资源已开通 | 任意 OpenAI 兼容 TTS |

电话场景优先 seeduplex；资源没开通或只想低成本跑通，就用本地 kokoro 走 pipeline。

## 注意

- `VOLC_API_KEY` 与 `TTS_API_KEY` 是两套东西：前者给火山原生接口（`X-Api-Key`），后者给 OpenAI 兼容分支（`Authorization: Bearer`）。
- 火山 V1 老接口（`/api/v1/tts`）用 `Authorization: Bearer;<token>`，且需要 `appid`，跟 V3 的 `X-Api-Key` 不通用。
- 不要在没验资源的情况下改 `TALK_ENGINE`——改完发现 403，会误判成配置写错。
