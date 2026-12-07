# Multi-Agent DTMF IVR & Full-Body Voice Routing Reference

Domain notes for adding configurable DTMF keypad routing and full-body agent voice bridging to NAS `modem-daemon` (Quectel EC20 + `hermer_hermes_net`).

## 1. DTMF Detection (EC20 Hardware + Audio Fallback)

- **Register URC pattern**: Add `r"^\+QTONEDET:"` to `URC_PATTERNS` in `app/modem.py` so unsolicited DTMF reports route to `on_urc` instead of being swallowed or misattributed.
- **Scoped activation**: Enable `AT+QTONEDET=1` only during the IVR greeting/menu window; send `AT+QTONEDET=0` immediately after a route is chosen to prevent human speech from false-triggering tones mid-call.
- **Barge-in on keypress**: Cancel greeting playback as soon as a valid digit arrives. Pair hardware `+QTONEDET` with an optional 8 kHz UAC PCM Goertzel detector as a secondary fallback.
- **Pre-cached PCM prompts**: Pre-synthesize fixed IVR audio (menu, transfer, fallback, comfort phrases) into a persistent local PCM cache (`/data/ivr_cache/`, keyed by content hash so `/data/ivr.yaml` hot-reloads regenerate changed prompts). Concatenate the welcome chime and cached menu PCM into one stream (with a ~0.12s gap) to eliminate the 2–3s live TTS pause while keeping DTMF barge-in active.

## 2. IVR Config & Safety Gates

- **Hot-reloadable toggle**: Store IVR settings (enabled flag, greeting text, timeout, digit map, default route, fallback route) in `/data/ivr.yaml` and reload by `mtime` (matching `clients.yaml` / `webhooks.yaml`). Setting `enabled: false` must immediately restore standard single-owner handling without restarting the container.
- **Owner whitelist**: Restrict IVR routing to whitelisted owner numbers by default so unknown callers cannot reach private agents with tool execution privileges.
- **Fast pre-route health probe**: Probe the selected backend with a short timeout (~1.5s) before handing off; on failure, speak a brief notice and fall back to the local Hermes backend instead of leaving an open silent line.

## 3. Full-Body Voice Bridge (`app/talk.py`)

Preserve each agent's own memory and tools without duplicating the audio pipeline:

- **Pluggable `VoiceBackend`**: Abstract `_llm_stream()` in `talk.py` behind a streaming backend interface so all targets reuse SenseVoice ASR, `SentenceSplitter`, Volc streaming TTS, call recording, and barge-in (`_abort_upstream` + `uac.flush`).
- **Delayed filler for tool latency**: Full-body agents often take 3–15s when invoking tools. Start a ~2.0s timer per turn: cancel it if the first sentence arrives in time (zero filler on fast replies); otherwise trigger cached `play_ack` (and periodic keepalive phrases) until speech begins.
- **Voice prompt & sanitization**: Inject a concise voice-style system instruction (spoken Chinese, 2–3 sentences, no Markdown/tables/code) and run a `voice_sanitize()` pass before `SentenceSplitter` to strip residual `*`, `#`, fenced code, and raw URLs.

## 4. Target Agent Integration Patterns

| Target | Transport & Endpoint | Session & Routing Details | Notes |
|---|---|---|---|
| **Hermes** | `POST http://hermes:8642/v1/chat/completions` (SSE) | `X-Hermes-Session-Key` + `X-Hermes-Session-Id` headers | Request `system` overlays as `ephemeral_system_prompt` without overwriting soul/memory/skills; emits `hermes.tool.progress` events. |
| **OpenMausBot** | `http://openmausbot:8080` (HTTP + WS via `omb-proxy.js`) | Join `openmausbot` to `hermer_hermes_net`; target bot ID + thread API | `omb-proxy.js` on `:8080` already reverse-proxies HTTP/WS to `127.0.0.1:8799` (`/hooks/*` to `8800`) — no separate bridge container needed. |
| **OpenClaw** | `POST http://openclaw:18789/v1/chat/completions` (SSE) | `x-openclaw-agent-id: <agentId>` header + `user` session key | Requires `gateway.http.endpoints.chatCompletions.enabled: true` in `openclaw.json` and container on `hermer_hermes_net`. |
| **GrokBot (`feishu-grokbot-bridge`)** | Reverse WebSocket `ws://<NAS_LAN_IP>:18766/ws/voice-bridge` | Bearer token from `clients.yaml`; `voice_msg_<req_id>` / `voice_chat_<call_id>` synthetic IDs | Runs inside `feishu-grokbot-bridge` (`app/voice_bridge.py`). Posts turns to `GROKBOT_WEBHOOK_URL` and intercepts `feishu_send`/`feishu_reply` MCP calls in `app/http_api.py` to return `delta`+`done` (allow ~85s timeout for cloud agent wake-up). |
| **Other Remote Tailscale Agents** | Reverse WebSocket `ws://<nas-ts-ip>:18766/ws/voice-bridge` (preferred) or HTTP SSE | Authenticate with existing `clients.yaml` bearer token; send `cancel` frames on barge-in | Prefer remote-initiated reverse WS over NAS-initiated TCP so sleeping/firewalled peers do not block calls; fall back to local Hermes when disconnected. |

## 5. Auditing & Patching NAS Containers Over SSH

- **Avoid shell-quoting traps**: Write inspection or patch scripts to local `.py` files in the scratch directory and run them with `/opt/data/venvs/nas-ops/bin/python3` (`paramiko` + `python-dotenv` for `/opt/data/nas-ops-mcp/.env`). Upload or stream multi-line patch scripts cleanly (e.g., via SFTP or `paramiko` stdin) rather than nesting triple-quoted strings inside `python3 -c`.
- **Verify Dockerfile `COPY` root before editing**: Inspect `Dockerfile` (`COPY app/ /app/`) so edits go to the actual build directory rather than a stray file in the project root.
- **Test IVR routes without dialing**: Check `GET /ivr/status` (`bridge_clients`) and exercise any digit route end-to-end with `POST /ivr/test` (`{"key": "2", "text": "..."}`) before asking the user to place a real call.
