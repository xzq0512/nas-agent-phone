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
    """Fast, smooth 2x upsampler from 8kHz to 16kHz via linear interpolation without coordinate overhead."""
    def __init__(self):
        self.last_val = 0.0

    def reset(self):
        self.last_val = 0.0

    def process(self, pcm_8k: bytes) -> bytes:
        if not pcm_8k:
            return b""
        arr = np.frombuffer(pcm_8k, dtype=np.int16)
        n = len(arr)
        if n == 0:
            return b""
        out = np.empty(n * 2, dtype=np.int16)
        out[0::2] = arr
        interp = np.empty(n, dtype=np.float32)
        interp[:-1] = (arr[:-1].astype(np.float32) + arr[1:].astype(np.float32)) * 0.5
        interp[-1] = arr[-1]
        out[1::2] = np.clip(interp, -32768, 32767).astype(np.int16)
        return out.tobytes()


class Downsampler24kTo8k:
    """3:1 decimation with 3-point moving-average smoothing and residual buffer to prevent phase click/drift."""
    def __init__(self):
        self.rem = np.zeros(0, dtype=np.int16)

    def reset(self):
        self.rem = np.zeros(0, dtype=np.int16)

    def process(self, pcm_24k: bytes) -> bytes:
        if not pcm_24k:
            return b""
        cur = np.frombuffer(pcm_24k, dtype=np.int16)
        if len(self.rem):
            cur = np.concatenate([self.rem, cur])
        n = len(cur)
        trim = n - (n % 3)
        self.rem = cur[trim:]
        if trim == 0:
            return b""
        arr = cur[:trim].astype(np.float32).reshape(-1, 3)
        smoothed = arr[:, 0] * 0.25 + arr[:, 1] * 0.5 + arr[:, 2] * 0.25
        return np.clip(smoothed, -32768, 32767).astype(np.int16).tobytes()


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
                self._ensure_playback()

            elif etype == "response.output_audio.delta":
                # 收到 24kHz 下行音频，带残差重采样后入低时延播放队列
                b64_delta = data.get("delta", "")
                if b64_delta:
                    pcm_24k = base64.b64decode(b64_delta)
                    pcm_8k = self.downsampler.process(pcm_24k)
                    if pcm_8k:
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
