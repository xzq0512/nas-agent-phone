"""
Doubao / Volcengine Seeduplex Real-Time Voice Model (1.2.6.1) bridge for modem-daemon.
Full-duplex end-to-end voice streaming over WebSocket with EC20 UAC sound card.
Optimized for ultra-low latency, jitter resilience, smooth resampling, and instant barge-in.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import queue
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional

if "/data/pylib" not in sys.path:
    sys.path.insert(0, "/data/pylib")

import numpy as np
import websockets

log = logging.getLogger("seeduplex")

SAMPLE_RATE_IN = 8000     # EC20 UAC recording rate
SAMPLE_RATE_UP = 16000    # Seeduplex upstream rate
SAMPLE_RATE_DOWN = 24000  # Seeduplex downstream rate
CHUNK_20MS_8K = 320       # 160 samples * 2 bytes = 320 bytes per 20ms
CHUNK_20MS_16K = 640      # 320 samples * 2 bytes = 640 bytes per 20ms


class Upsampler8kTo16k:
    """Stateful windowed-sinc half-band FIR upsampler (8 kHz -> 16 kHz)."""

    def __init__(self, half_taps: int = 8):
        # 15-tap symmetric half-band kernel at 16 kHz; odd samples interpolate 8 kHz input.
        n = np.arange(-half_taps + 1, half_taps, dtype=np.float32)  # e.g. -7..+7 (15 taps)
        # Ideal sinc(n/2) * Blackman window, keeping only odd indices for interpolation
        idx = np.arange(0, 2 * half_taps - 1, dtype=np.float32) - (half_taps - 1)
        odd_mask = (np.abs(idx) % 2) == 1
        odd_idx = idx[odd_mask]
        win = np.blackman(2 * half_taps - 1)[odd_mask].astype(np.float32)
        taps = np.sinc(odd_idx * 0.5).astype(np.float32) * win
        taps /= np.sum(taps)
        self._taps = taps[::-1].copy()  # reversed for dot-product/convolve
        self._k = len(taps)
        self._half = self._k // 2
        self._buf = np.zeros(self._k - 1, dtype=np.float32)

    def reset(self):
        self._buf.fill(0.0)

    def process(self, pcm_8k: bytes) -> bytes:
        if not pcm_8k:
            return b""
        arr = np.frombuffer(pcm_8k, dtype=np.int16).astype(np.float32)
        n = len(arr)
        if n == 0:
            return b""
        padded = np.concatenate([self._buf, arr])
        self._buf = padded[-(self._k - 1):].copy()
        # Even samples: exact delayed input aligned with filter group delay (self._half - 1)
        even = padded[self._half - 1 : self._half - 1 + n]
        # Odd samples: FIR-interpolated midpoints
        odd = np.convolve(padded, self._taps, mode="valid")[:n]
        out = np.empty(n * 2, dtype=np.float32)
        out[0::2] = even
        out[1::2] = odd
        return np.clip(out, -32768.0, 32767.0).astype(np.int16).tobytes()


class Downsampler24kTo8k:
    """Stateful windowed-sinc anti-aliasing FIR low-pass filter + 3:1 decimator (24 kHz -> 8 kHz)."""

    def __init__(self, num_taps: int = 31, cutoff_hz: float = 3600.0):
        fc = cutoff_hz / SAMPLE_RATE_DOWN
        m = num_taps - 1
        n = np.arange(num_taps, dtype=np.float32) - m / 2.0
        taps = np.sinc(2.0 * fc * n).astype(np.float32) * np.blackman(num_taps).astype(np.float32)
        taps /= np.sum(taps)
        self._taps = taps[::-1].copy()
        self._pad = m
        self._buf = np.zeros(self._pad, dtype=np.float32)

    def reset(self):
        self._buf.fill(0.0)

    def process(self, pcm_24k: bytes) -> bytes:
        if not pcm_24k:
            return b""
        cur = np.frombuffer(pcm_24k, dtype=np.int16).astype(np.float32)
        if len(cur) == 0:
            return b""
        buf = np.concatenate([self._buf, cur])
        valid_len = len(buf) - self._pad
        if valid_len <= 0:
            self._buf = buf
            return b""
        m = (valid_len + 2) // 3
        filtered = np.convolve(buf, self._taps, mode="valid")
        decimated = filtered[0 : m * 3 : 3]
        self._buf = buf[m * 3 :].copy()
        return np.clip(decimated, -32768.0, 32767.0).astype(np.int16).tobytes()


class SeeduplexRunner:
    def __init__(self, phone, api_key: str, voice: str = "zh_female_vv_jupiter_bigtts",
                 url: str = "wss://openspeech.bytedance.com/api/v3/duplex/realtime/dialogue"):
        self.p = phone
        self.api_key = api_key
        self.voice = voice
        self.url = url
        self.running = False
        self.transcript: List[Dict[str, Any]] = []
        self.ws = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._play_proc: Optional[subprocess.Popen] = None
        self._play_lock = threading.Lock()
        self._audio_queue: queue.Queue = queue.Queue(maxsize=100)
        self.ended_by = "completed"
        self._hangup_requested = False
        self.hub = getattr(phone, "hub", None)

        self.upsampler = Upsampler8kTo16k()
        self.downsampler = Downsampler24kTo8k()
        self._fade_in_rem = 0

    def converse(self, system: str, opening: str = "", max_turns: int = 20, hangup_at_end: bool = True) -> dict:
        self.p._require_active()
        self.transcript = []
        self.running = True
        self.ended_by = "completed"
        self._hangup_requested = False
        self.upsampler.reset()
        self.downsampler.reset()

        if not self.p.uac:
            raise RuntimeError("UAC sound card not initialized for phone")
        
        # 开启 EC20 模组 QPCMV 音频路由及声卡录音
        log.info("Enabling QPCMV hardware audio routing and UAC capture...")
        self.p._audio_on()

        log.info("Starting Seeduplex full-duplex session, voice=%s", self.voice)
        try:
            asyncio.run(self._async_run(system, opening))
        except Exception as e:
            log.exception("Seeduplex runner failed: %s", e)
            self.ended_by = f"error: {e}"
        finally:
            self._stop_playback()
            self.running = False
            try:
                self.p._audio_off()
            except Exception:
                pass
            if hangup_at_end or self._hangup_requested:
                try:
                    if self.p.call.state == "active":
                        self.p.hangup()
                except Exception:
                    pass

        return {
            "ok": not self.ended_by.startswith("error"),
            "engine": "seeduplex",
            "ended_by": self.ended_by,
            "transcript": self.transcript,
        }

    async def _async_run(self, system: str, opening: str):
        headers = {
            "X-Api-Key": self.api_key,
        }
        self._loop = asyncio.get_running_loop()

        async with websockets.connect(
            self.url,
            additional_headers=headers,
            ping_interval=15,
            ping_timeout=10,
            max_size=10 * 1024 * 1024,
        ) as ws:
            self.ws = ws
            # 1. 创建会话 session.create
            session_req = {
                "type": "session.create",
                "session": {
                    "model": "1.2.6.1",
                    "instructions": system,
                    "audio": {
                        "input": {"format": {"type": "pcm", "rate": SAMPLE_RATE_UP}},
                        "output": {
                            "format": {"type": "pcm_s16le", "rate": SAMPLE_RATE_DOWN},
                            "voice": self.voice,
                            "speed": 0,
                            "loudness": 0,
                        },
                    },
                    "tools": self._build_tools(),
                },
            }
            await ws.send(json.dumps(session_req))

            # 2. 开启音频播放线程与 UAC 上行流协程
            play_thread = threading.Thread(target=self._play_worker, daemon=True)
            play_thread.start()

            mic_task = asyncio.create_task(self._mic_stream_task())
            recv_task = asyncio.create_task(self._recv_loop())

            # 3. 发送开场白打招呼（若有）
            if opening:
                greet_event = {
                    "type": "speech_text_buffer.commit",
                    "text": opening,
                }
                await ws.send(json.dumps(greet_event))
                self.transcript.append({"who": "assistant", "text": opening})

            done, pending = await asyncio.wait(
                {mic_task, recv_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for t in pending:
                t.cancel()

            # 4. 会话结束通知
            try:
                await ws.send(json.dumps({"type": "session.close"}))
            except Exception:
                pass

    def _build_tools(self) -> List[Dict[str, Any]]:
        return [
            {
                "type": "function",
                "name": "hangup_call",
                "description": "当对方明确表示要结束通话、再见、挂了，或者事情已经交代完毕时，调用此函数挂断电话。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "reason": {"type": "string", "description": "挂断原因，例如：正常告别、对方无应答等"}
                    },
                    "required": ["reason"]
                }
            },
            {
                "type": "function",
                "name": "dispatch_task",
                "description": "当机主交代需要后台助理去办的事情（查资料、操作电脑、发消息、记事等）时调用此函数派发任务。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "task_description": {"type": "string", "description": "任务的具体完整描述"}
                    },
                    "required": ["task_description"]
                }
            }
        ]

    async def _mic_stream_task(self):
        """Read 8kHz PCM from EC20 UAC, upsample to 16kHz, send 20ms chunks strictly on time with drift correction."""
        uac = self.p.uac
        seen = uac.pos()
        tick = 0.02  # 20 ms
        next_time = time.time()
        last_log_time = 0

        while self.running and self.p.call.state == "active":
            now_pos = uac.pos()
            lag = now_pos - seen

            # 延迟漂移纠正：若滞后超过 100ms（5 帧），跳到最新时刻避免累积时延
            if lag > CHUNK_20MS_8K * 5:
                seen = now_pos - CHUNK_20MS_8K
                lag = CHUNK_20MS_8K

            if lag >= CHUNK_20MS_8K:
                chunk_8k = uac.read(seen, seen + CHUNK_20MS_8K)
                seen += CHUNK_20MS_8K
                chunk_16k = self.upsampler.process(chunk_8k)

                # 能量采样监控
                arr_samples = np.frombuffer(chunk_8k, dtype=np.int16)
                rms = np.sqrt(np.mean(arr_samples.astype(np.float32) ** 2)) if len(arr_samples) else 0
                if rms > 300 and time.time() - last_log_time > 3.0:
                    log.info("Mic voice energy detected: rms=%.1f", rms)
                    last_log_time = time.time()
            else:
                chunk_16k = b"\x00" * CHUNK_20MS_16K

            b64_audio = base64.b64encode(chunk_16k).decode("ascii")
            event = {
                "type": "input_audio_buffer.append",
                "audio": b64_audio,
            }
            try:
                await self.ws.send(json.dumps(event))
            except Exception:
                break

            next_time += tick
            sleep_s = next_time - time.time()
            if sleep_s > 0:
                await asyncio.sleep(sleep_s)
            else:
                # 赶不上节拍时轻微对齐
                next_time = time.time()

    async def _recv_loop(self):
        """Receive downstream events from Doubao Seeduplex server."""
        current_ai_text = []

        async for raw_msg in self.ws:
            if not self.running or self.p.call.state != "active":
                break
            data = json.loads(raw_msg)
            etype = data.get("type")

            if etype == "conversation.item.input_audio_transcription.started":
                # 用户开口说话，触发原生实时打断！
                log.info("User speech detected -> instant barge-in interrupt")
                self._stop_playback()

            elif etype == "conversation.item.input_audio_transcription.completed":
                transcript = data.get("transcript", "")
                if transcript.strip():
                    log.info("Caller said: %s", transcript)
                    self.transcript.append({"who": "caller", "text": transcript})

            elif etype == "response.output_text.delta":
                delta = data.get("delta", "")
                current_ai_text.append(delta)

            elif etype == "response.output_text.done":
                full_text = "".join(current_ai_text).strip()
                if full_text:
                    log.info("AI said: %s", full_text)
                    self.transcript.append({"who": "assistant", "text": full_text})
                current_ai_text = []

            elif etype == "response.output_audio.started":
                self._fade_in_rem = 40  # 5 ms fade-in @ 8 kHz to prevent click
                self._ensure_playback()

            elif etype == "response.output_audio.delta":
                # 收到 24kHz 下行音频，抗混叠重采样后入低时延播放队列
                b64_delta = data.get("delta", "")
                if b64_delta:
                    pcm_24k = base64.b64decode(b64_delta)
                    pcm_8k = self.downsampler.process(pcm_24k)
                    if pcm_8k:
                        if self._fade_in_rem > 0:
                            arr = np.frombuffer(pcm_8k, dtype=np.int16).astype(np.float32)
                            k = min(len(arr), self._fade_in_rem)
                            start_gain = (40 - self._fade_in_rem) / 40.0
                            end_gain = (40 - self._fade_in_rem + k) / 40.0
                            arr[:k] *= np.linspace(start_gain, end_gain, k, endpoint=False, dtype=np.float32)
                            self._fade_in_rem -= k
                            pcm_8k = arr.astype(np.int16).tobytes()
                        try:
                            self._audio_queue.put_nowait(pcm_8k)
                        except queue.Full:
                            pass

            elif etype == "response.output_audio.done":
                pass

            elif etype == "response.function_call_arguments.done":
                # 执行工具调用
                call_id = data.get("call_id")
                name = data.get("name")
                args_str = data.get("arguments", "{}")
                log.info("Function call: %s(call_id=%s, args=%s)", name, call_id, args_str)
                result = await self._handle_function_call(name, args_str)
                
                # 回传 FC 执行结果
                resp_event = {
                    "type": "conversation.item.create",
                    "item": {
                        "type": "function_call_output",
                        "call_id": call_id,
                        "output": json.dumps(result, ensure_ascii=False)
                    }
                }
                await self.ws.send(json.dumps(resp_event))

                if name == "hangup_call":
                    self.ended_by = "goodbye"
                    self._hangup_requested = True
                    break

            elif etype == "session.closed":
                log.info("Seeduplex session closed by server")
                break

            elif etype == "error":
                log.error("Seeduplex server error: %s", data)
                self.ended_by = f"server_error: {data}"
                break

    async def _handle_function_call(self, name: str, args_str: str) -> dict:
        try:
            args = json.loads(args_str)
        except Exception:
            args = {}

        if name == "hangup_call":
            log.info("Executing hangup_call: %s", args.get("reason"))
            return {"status": "ok", "message": "通话即将挂断"}

        elif name == "dispatch_task":
            desc = args.get("task_description", "")
            log.info("Dispatching task to hub: %s", desc)
            if self.hub:
                task_id = self.hub.create_task(self.p.call.number, desc)
                return {"status": "ok", "task_id": task_id, "message": f"任务已建立，任务编号 #{task_id}"}
            return {"status": "ok", "message": "任务已记录"}

        return {"status": "error", "message": f"未知函数: {name}"}

    def _ensure_playback(self):
        with self._play_lock:
            if self._play_proc is None or self._play_proc.poll() is not None:
                dev = self.p.uac.dev
                # 使用 low-latency aplay 参数：80ms 驱动缓冲，20ms 周期，彻底消除播放滞后
                self._play_proc = subprocess.Popen(
                    [
                        "aplay", "-q", "-D", dev,
                        "-f", "S16_LE", "-r", "8000", "-c", "1", "-t", "raw",
                        "--buffer-time=80000", "--period-time=20000"
                    ],
                    stdin=subprocess.PIPE,
                )

    def _stop_playback(self):
        """Immediately terminate aplay and drop pending audio buffer (barge-in)."""
        with self._play_lock:
            self.downsampler.reset()
            while not self._audio_queue.empty():
                try:
                    self._audio_queue.get_nowait()
                except queue.Empty:
                    break
            if self._play_proc is not None:
                proc = self._play_proc
                self._play_proc = None
                try:
                    if proc.stdin:
                        proc.stdin.close()
                except Exception:
                    pass
                try:
                    proc.terminate()
                    proc.wait(timeout=1.5)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=1.5)
                    except Exception:
                        pass
            if self.p.uac:
                self.p.uac.notify_playback_clear()

    def _play_worker(self):
        """Feed 8kHz PCM to aplay stdin."""
        while self.running:
            try:
                chunk = self._audio_queue.get(timeout=0.05)
            except queue.Empty:
                continue
            if chunk is None or not self.running:
                break
            with self._play_lock:
                if self._play_proc and self._play_proc.stdin:
                    try:
                        self._play_proc.stdin.write(chunk)
                        self._play_proc.stdin.flush()
                        if self.p.uac:
                            self.p.uac.notify_playback(chunk)
                    except Exception:
                        self._play_proc = None
