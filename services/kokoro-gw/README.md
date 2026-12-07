# kokoro-gw — 本地 Kokoro TTS OpenAI 兼容网关

将本地 `kokoro-tts`（`kokoro-fastapi-cpu`）暴露为标准的 OpenAI `/v1/audio/speech` 接口，供 `modem-daemon`、`OpenMausBot` 和 `Hermes` 在内网免费使用（当云端 TTS 欠费或无公网额度时作为零成本主备方案）。

## 配置要点（`default.conf`）

- 代理后端 `http://172.17.0.1:18880`（按实际 `kokoro-tts` 容器端口调整）。
- 拦截 `GET /v1/models` 返回空列表，引导客户端（如 OpenMausBot `chatterbox.js`）回落至 `/v1/audio/voices` 获取完整音色列表。
- 必须接入与 `modem-daemon` 相同的 Docker 网络（`hermer_hermes_net`），使 `modem-daemon` 可直接通过 `http://kokoro-gw/v1/audio/speech` 访问。

## 在 `modem-daemon` 中启用

```ini
TTS_ENGINE=openai
TTS_URL=http://kokoro-gw/v1/audio/speech
TTS_MODEL=kokoro
TTS_VOICE=zf_xiaobei
TTS_API_KEY=
```
