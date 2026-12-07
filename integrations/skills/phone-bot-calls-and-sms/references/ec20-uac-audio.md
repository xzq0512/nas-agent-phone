# Quectel EC20 UAC Audio & Call Recording Reference

Domain notes for NAS `modem-daemon` deployments using a Quectel EC20 modem in USB Audio Class (UAC) mode.

## UAC Audio Path Parameters

- **Interface**: Modem enumerates as a Linux ALSA USB sound card (reported in `modem_status` as `uac_card`, e.g. `EC20CEHDLG`).
- **PCM Format**: Fixed `8000 Hz`, `16-bit` signed little-endian linear PCM, `Mono` (full-duplex; ~640 bytes / 40 ms on capture, 1600 bytes / 100 ms on playback).
- **Modem AT Prerequisites** (managed by `modem-daemon`, do not run manually on `/dev/modem`):
  - Persistent USB UAC descriptor: `AT+QCFG="USBCFG",0x2C7C,0x0125,<...>,1` (7th function flag = `1`).
  - Per-boot UAC voice routing: `AT+QPCMV=1,2` (not saved across reboot).
- **VoLTE**: Verify IMS registration via `modem_status` (`+QCFG: "ims",0,1`).

## Call Recording Architecture Comparison

| Approach | Bidirectional | Reliability | Verdict |
|---|---|---|---|
| **In-process `modem-daemon` UAC PCM tee (dual-track)** | Full (L=downlink capture, R=uplink playback) | High — single ALSA owner, no AT contention, disk-bounded length | **Preferred** |
| External ALSA `dsnoop` + `arecord` | Downlink easy; uplink needs post-muxing | Medium — prone to ALSA device contention and clock drift | Fallback only |
| Modem-internal `AT+QAUDRD` to UFS | Firmware-dependent | Poor — many EC20 firmware builds return `ERROR`, UFS flash is tiny, and it can conflict with UAC | **Avoid** |

## Recommended In-Process Recording Design

1. **Single call-scoped ALSA owner**: Avoid spawning per-turn `arecord`/`aplay` subprocesses during a call; hold one capture stream per active call and fan frames out to both the recorder and `listen`/VAD/ASR.
2. **Clock-aligned dual-track capture**:
   - Start recorder on `state=active`; always finalize in `finally` on `state=ended` (including abnormal disconnects) so partial audio is preserved.
   - Write downlink (remote party) to **Left (L)** and tee uplink (`say`/`play_audio` PCM) to **Right (R)**, zero-filling R when idle against the capture clock to prevent drift.
3. **Crash-safe persistence & async transcode**:
   - Stream raw PCM or dual-channel WAV during the call, then transcode asynchronously after hangup via `ffmpeg` to stereo Opus (`.opus`, 24–32 kbps) so hangup/redial is never blocked.
   - Store `<call_id>.opus` alongside `<call_id>.json` metadata (number, direction, timestamps, duration, transcript, sha256) with a configurable retention policy (e.g. 90 days) and global toggle.
4. **MCP surface & verification**:
   - Expose `recording_id` / `recording_path` on `converse` and `call_status`, plus `list_recordings` and `get_recording(call_id)`.
   - Verify with a single test call: confirm `.opus` + `.json` generation within 10s of hangup, clean L/R channel separation with no drift, and intact audio on abrupt hangup.
