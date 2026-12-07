#!/usr/bin/env python3
"""本地 ASR 服务：把 SenseVoice / faster-whisper 包成 MausBot 需要的 /v1/asr 协议。

MausBot 的 server/tts/fish.js 调 Fish Audio：
    POST {OMB_FISH_AUDIO_API}/v1/asr
    multipart: audio=<file>, ignore_timestamps, diarize, tag_audio_events
    header: authorization: Bearer <key>
    返回: {"text": "..."}

本服务实现同一协议，返回 {"text": "..."}，key 只做占位校验（不校验值）。
引擎优先 SenseVoice（快），模型缺失时回落 faster-whisper。
"""
from __future__ import annotations

import io
import json
import os
import re
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = int(os.environ.get("ASR_PORT", "18890"))
MODEL_DIR = Path(os.environ.get("ASR_MODEL_DIR", "/models/sensevoice"))
LANG = os.environ.get("ASR_LANG", "zh")
THREADS = int(os.environ.get("ASR_THREADS", "6"))
MAX_BYTES = int(os.environ.get("ASR_MAX_BYTES", str(25 * 1024 * 1024)))

_lock = threading.Lock()
_engine = None
_kind = None


def _log(msg: str) -> None:
    print(f"[asr] {msg}", flush=True)


def _load() -> None:
    """惰性加载：优先 SenseVoice，其次 faster-whisper。"""
    global _engine, _kind
    if _engine is not None:
        return
    tokens = MODEL_DIR / "tokens.txt"
    onnx = MODEL_DIR / "model.int8.onnx"
    if not onnx.exists():
        onnx = MODEL_DIR / "model.onnx"
    if tokens.exists() and onnx.exists():
        import sherpa_onnx

        _engine = sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=str(onnx),
            tokens=str(tokens),
            num_threads=THREADS,
            language=LANG or "auto",
            use_itn=True,
        )
        _kind = "sensevoice"
        _log(f"loaded SenseVoice {onnx}")
        return
    from faster_whisper import WhisperModel

    _engine = WhisperModel(str(MODEL_DIR), device="cpu", compute_type="int8", cpu_threads=THREADS)
    _kind = "whisper"
    _log(f"loaded faster-whisper {MODEL_DIR}")


def _to_pcm16k(raw: bytes) -> bytes:
    """任意音频 -> 16 kHz 单声道 s16le。ffmpeg 从 stdin 读，避免临时文件。"""
    out = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0",
         "-f", "s16le", "-ac", "1", "-ar", "16000", "pipe:1"],
        input=raw, capture_output=True, timeout=120,
    )
    if out.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {out.stderr.decode('utf-8', 'replace')[:200]}")
    return out.stdout


def transcribe(raw: bytes) -> str:
    import numpy as np

    pcm = _to_pcm16k(raw)
    if not pcm:
        return ""
    audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
    with _lock:
        _load()
        if _kind == "sensevoice":
            stream = _engine.create_stream()
            stream.accept_waveform(16000, audio)
            _engine.decode_stream(stream)
            return (stream.result.text or "").strip()
        segments, _info = _engine.transcribe(
            audio, language=LANG or None, beam_size=1, vad_filter=True,
            initial_prompt="以下是普通话录音的简体中文转写。",
        )
        return "".join(s.text for s in segments).strip()


def parse_multipart(body: bytes, boundary: bytes) -> bytes | None:
    """取出第一个 audio 字段的二进制内容。"""
    sep = b"--" + boundary
    for part in body.split(sep):
        if b"name=\"audio\"" not in part and b'name="file"' not in part:
            continue
        head, _, data = part.partition(b"\r\n\r\n")
        if not _:
            continue
        return data.rstrip(b"\r\n-")
    return None


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        _log(fmt % args)

    def _send(self, code: int, payload: dict) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json; charset=utf-8")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path in ("/health", "/v1/health"):
            return self._send(200, {"ok": True, "engine": _kind, "model": str(MODEL_DIR)})
        if self.path == "/v1/models":
            return self._send(200, {"object": "list", "data": [
                {"id": "transcribe-1-pro", "object": "model", "owned_by": "local"}]})
        return self._send(404, {"error": f"no route: GET {self.path}"})

    def do_POST(self):
        if self.path not in ("/v1/asr", "/asr"):
            return self._send(404, {"error": f"no route: POST {self.path}"})
        length = int(self.headers.get("content-length") or 0)
        if length <= 0:
            return self._send(400, {"error": "empty body"})
        if length > MAX_BYTES:
            return self._send(413, {"error": f"audio exceeds {MAX_BYTES} bytes"})
        body = self.rfile.read(length)

        ctype = (self.headers.get("content-type") or "").lower()
        audio = None
        if ctype.startswith("multipart/form-data"):
            m = re.search(r"boundary=(?:\"([^\"]+)\"|([^;]+))", ctype)
            if m:
                audio = parse_multipart(body, (m.group(1) or m.group(2)).strip().encode())
        else:
            audio = body
        if not audio:
            return self._send(400, {"error": "no audio field in request"})

        try:
            text = transcribe(audio)
        except Exception as e:  # noqa: BLE001
            _log(f"transcribe failed: {e}")
            return self._send(502, {"error": str(e)[:300]})
        _log(f"ok {len(audio)} bytes -> {len(text)} chars")
        return self._send(200, {"text": text})


if __name__ == "__main__":
    _log(f"listening on 0.0.0.0:{PORT}, model dir {MODEL_DIR}")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
