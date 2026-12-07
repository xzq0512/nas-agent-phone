# asr-local — 本地语音识别服务（SenseVoice / faster-whisper）

将本地 ONNX 量化版 **SenseVoice**（通过 `sherpa-onnx` 推理）与兜底 **faster-whisper** 封装为兼容 `/v1/asr` 的 HTTP 服务，供 OpenMausBot 及本地语音链路低延迟调用，不依赖公网连接。

## 特性

- 优先加载 `/models/sensevoice/model.int8.onnx` + `tokens.txt`（CPU int8 极速推理）；缺失时自动回落 `faster-whisper`。
- 内置 `ffmpeg` 管道重采样，支持任意格式音频直接转 16kHz 单声道 s16le。
- 提供 `GET /health`、`GET /v1/models`、`POST /v1/asr`（兼容 `multipart/form-data` 与裸流）。

## 环境变量

| 变量 | 默认值 | 说明 |
|---|---|---|
| `ASR_PORT` | `18890` | 监听端口 |
| `ASR_MODEL_DIR` | `/models/sensevoice` | 模型目录 |
| `ASR_LANG` | `zh` | 识别语言 |
| `ASR_THREADS` | `6` | CPU 推理线程数 |
| `ASR_MAX_BYTES` | `26214400` | 最大请求体积（25MB） |

## 挂载建议

在 NAS Docker 中与 `modem-daemon/data/sensevoice` 共享同一份模型文件目录（映射为 `/models/sensevoice`），避免重复占用磁盘空间。
