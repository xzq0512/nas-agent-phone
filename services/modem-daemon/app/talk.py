"""Low-latency turn taking on top of Phone.

EC2x (USB sound card): true streaming VAD on live call audio, optional barge-in (BARGE_IN=1).
A7670 (no audio streaming, so we fake it):

* listen_turn: record in short back-to-back chunks (AT+CREC=2 -> stop -> start next -> pull previous),
  run an energy VAD on each chunk and stop as soon as the caller has been silent for `end_silence_s`.
  Whisper runs in the background on every chunk that contained speech, so the transcript is usually
  ready the moment the end of speech is detected.
* ack clips ("嗯") are synthesised once, kept on the module and played instantly (no upload).
* converse: the whole say -> listen -> LLM -> say loop runs here, so an agent only makes one tool call.
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import queue
import re
import threading
import time
import urllib.request
import uuid
import wave

import httpkeep

import numpy as np

# Auto load /data/.env if present
if os.path.exists("/data/.env"):
    try:
        with open("/data/.env", "r", encoding="utf-8") as _f:
            for _l in _f:
                _l = _l.strip()
                if _l and not _l.startswith("#") and "=" in _l:
                    _k, _v = _l.split("=", 1)
                    if _k.strip() not in os.environ or not os.environ[_k.strip()]:
                        os.environ[_k.strip()] = _v.strip()
    except Exception as _e:
        log.warning("Failed to load /data/.env: %s", _e)


log = logging.getLogger("talk")

RATE = 8000                       # A7670 records 8 kHz / 16-bit / mono WAV
FRAME = 160                       # 20 ms
CHAT_URL = os.environ.get("CHAT_URL", "https://api.minimaxi.com/v1/text/chatcompletion_v2")
CHAT_MODEL = os.environ.get("CHAT_MODEL", "MiniMax-Text-01")
CHAT_KEY = os.environ.get("CHAT_API_KEY", "") or os.environ.get("TTS_API_KEY", "")

TALK_ENGINE = os.environ.get("TALK_ENGINE", "pipeline").lower()
VOLC_API_KEY = os.environ.get("VOLC_API_KEY", "")
SEEDUPLEX_VOICE = os.environ.get("SEEDUPLEX_VOICE", "zh_female_vv_jupiter_bigtts")
SEEDUPLEX_URL = os.environ.get("SEEDUPLEX_URL", "wss://openspeech.bytedance.com/api/v3/duplex/realtime/dialogue")


DEFAULT_SYSTEM = (
    "你是机主的 AI 语音助理“小赫”，正在打电话。说话要像真人打电话一样自然、口语化、简短、高情商有温度，先接住对方的话再往下问，"
    "每次一到两句，不超过30个字，不要用表情、括号、列表或英文标点。"
    "电话音质差，识别可能有错字，按最合理的意思理解；实在听不懂就请对方再说一遍。"
    "对方表示要结束（再见、挂了、没事了等），就礼貌道别，并在回复末尾加上[挂断]。")


TASK_WAIT_S = float(os.environ.get("TASK_WAIT_S", "25"))
OWNER_OPENING = os.environ.get("OWNER_OPENING", "主人，我在呢，有什么要我办的？")
TASK_SYSTEM = (
    "\n现在通话的是机主本人，称呼他“主人”（每次开口第一句以“主人”开头）。你背后有机主的 Hermes 主助理，能用机主的全部能力（联网查资料、日程、文件、发消息、操作电脑和各种工具）。"
    "机主让你办事、查东西，或者问需要实时信息、你不确定的问题时：先口头答应一句（如“好，我查一下”），"
    "并在回复末尾加上[任务:把机主的要求完整写清楚，带上必要细节]。一次只派一个任务，绝不编造结果。"
    "后台的进展会以【后台任务】系统消息告诉你，你再用口语转述给机主。"
    "后台问机主问题时，机主回答后，在回复末尾加上[答复#任务号:机主的回答]。"
    "简单闲聊和常识问题直接回答，不用派任务。")
_TAG_TASK = re.compile(r"\[任务[:：](.+?)\]")
_TAG_ANSWER = re.compile(r"\[答复#(\d+)[:：](.+?)\]")
_TAG_ANY = re.compile(r"\[(任务|答复#\d+)[:：].*?\]")
_TAG_STRIP = re.compile(r"\[(?:挂断|END|DEFERRED_CALLBACK|(?:任务|答复#\d+)[:：][^\]]*)\]")

STREAM_LLM = os.environ.get("STREAM_LLM", "1") != "0"
TTS_SOFT_SPLIT_CHARS = max(6, int(os.environ.get("TTS_SOFT_SPLIT_CHARS", "8")))
TTS_HARD_SPLIT_CHARS = max(20, int(os.environ.get("TTS_HARD_SPLIT_CHARS", "42")))
_HARD_PUNCT = set("。！？!?;；\n")
_SOFT_PUNCT = set("，,、")


class SentenceSplitter:
    """Incremental Chinese/English sentence chunker for streaming LLM -> TTS.

    Buffers `[...]` control tags (`[挂断]`, `[任务:...]`, `[答复#n:...]`) so they are
    stripped from spoken output while preserved in `raw_text`.
    """

    def __init__(self, soft_max_chars: int = TTS_SOFT_SPLIT_CHARS, hard_max_chars: int = TTS_HARD_SPLIT_CHARS):
        self.soft_max = max(6, int(soft_max_chars))
        self.hard_max = max(self.soft_max + 4, int(hard_max_chars))
        self._buf = ""
        self._in_tag = False
        self._tag_buf = ""
        self.raw_parts: list[str] = []

    @property
    def raw_text(self) -> str:
        return "".join(self.raw_parts)

    def feed(self, chunk: str) -> list[str]:
        if not chunk:
            return []
        self.raw_parts.append(chunk)
        out: list[str] = []
        for ch in chunk:
            if self._in_tag:
                self._tag_buf += ch
                if ch == "]":
                    # Finished bracketed token; drop if it's a control tag, else keep text
                    cleaned = _TAG_STRIP.sub("", self._tag_buf)
                    self._in_tag = False
                    self._tag_buf = ""
                    if cleaned:
                        self._buf += cleaned
                elif len(self._tag_buf) > 240:
                    # Unclosed bracket too long: treat as normal text
                    self._buf += self._tag_buf
                    self._in_tag = False
                    self._tag_buf = ""
                continue

            if ch == "[":
                # Flush any complete text before a control tag starts if buffer is long
                self._in_tag = True
                self._tag_buf = ch
                continue

            self._buf += ch
            # Hard sentence end punctuation
            if ch in _HARD_PUNCT:
                seg = self._buf.strip()
                if seg:
                    out.append(seg)
                self._buf = ""
                continue
            # Soft comma split when clause is long enough for natural phrasing
            if ch in _SOFT_PUNCT and len(self._buf.strip()) >= self.soft_max:
                seg = self._buf.strip()
                if seg:
                    out.append(seg)
                self._buf = ""
                continue
            # Hard length guard for unpunctuated output
            if len(self._buf.strip()) >= self.hard_max:
                seg = self._buf.strip()
                if seg:
                    out.append(seg)
                self._buf = ""
        return out

    def flush(self) -> list[str]:
        if self._in_tag and self._tag_buf:
            cleaned = _TAG_STRIP.sub("", self._tag_buf)
            self._buf += cleaned
            self._in_tag = False
            self._tag_buf = ""
        seg = _TAG_STRIP.sub("", self._buf).strip()
        self._buf = ""
        return [seg] if seg else []


def _estimate_spoken_prefix(text: str, played_s: float | None, audio_s: float | None) -> str:
    """Estimate the portion of `text` actually heard by the caller before barge-in."""
    if not text:
        return ""
    if played_s is None or played_s <= 0.05:
        return ""
    if audio_s is None or audio_s <= 0.0:
        return text
    ratio = played_s / audio_s
    if ratio >= 0.92:
        return text
    n = max(1, min(len(text), int(round(len(text) * ratio))))
    return text[:n]


def wav_pcm(data: bytes) -> bytes:
    try:
        with wave.open(io.BytesIO(data)) as w:
            return w.readframes(w.getnframes())
    except Exception:
        return data[44:] if data[:4] == b"RIFF" else data


def pcm_wav(pcm: bytes) -> bytes:
    b = io.BytesIO()
    with wave.open(b, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(RATE); w.writeframes(pcm)
    return b.getvalue()


def frame_rms(pcm: bytes) -> np.ndarray:
    a = np.frombuffer(pcm[: len(pcm) // (2 * FRAME) * 2 * FRAME], dtype=np.int16).astype(np.float32)
    if not len(a):
        return np.zeros(0)
    return np.sqrt((a.reshape(-1, FRAME) ** 2).mean(axis=1))


class Talker:
    def __init__(self, phone):
        self.p = phone
        self.vad_min = float(os.environ.get("VAD_MIN_RMS", "250"))
        self.barge_in = os.environ.get("BARGE_IN", "0") == "1"
        self._acks: dict[str, str] = {}
        self._ack_pcm: dict[str, bytes] = {}
        self.hub = None                  # tasks.TaskHub, set by the hub itself
        self._owner_call = False
        self._jobs_lock = threading.Lock()
        self._jobs: dict[str, dict] = {}

    def owner_call_active(self) -> bool:
        return self._owner_call and self.p.call.state == "active"

    def _inbox_ready(self) -> bool:
        return self.hub is not None and self._owner_call and not self.hub.inbox.empty()

    # ------------------------------------------------------------------ module helpers
    def _cmd(self, c, **kw):
        kw.setdefault("timeout", 10)
        kw.setdefault("check", False)
        return self.p.modem.cmd(c, **kw)

    def _rec_start(self, path):
        # right after AT+CREC=0 the module may still be closing the previous file and answer ERROR
        for attempt in range(20):
            self.p._rec_done.clear()
            p = self._cmd(f'AT+CREC=2,"{path}"', expect=("+CREC:",))
            if p.final == "OK":
                return
            if self.p.call.state != "active":
                break
            time.sleep(0.05 if attempt < 5 else 0.15)
        raise RuntimeError(f"cannot start recording ({p.final})")

    def _rec_stop(self):
        self._cmd("AT+CREC=0", expect=("+CREC:",))

    def _pull(self, path) -> bytes:
        p = self._cmd(f'AT+CFTRANTX="{path}"', timeout=60, expect=("+CFTRANTX:",))
        self._cmd(f"AT+FSDEL={path.split('/', 1)[1]}", timeout=5)
        return wav_pcm(bytes(p.binary))

    # ------------------------------------------------------------------ listening
    def listen_turn(self, max_s: float = 15, start_timeout_s: float = 6, end_silence_s: float = 0.8,
                    chunk_s: float = 1.0, transcribe: bool = True, ack: str = "", on_text=None, wake=None) -> dict:
        """Listen until the caller finishes one utterance (VAD endpoint), then return its text."""
        self.p._require_active()
        if self.p.ec20:
            return self._listen_turn_uac(max_s, start_timeout_s, end_silence_s, transcribe, ack, on_text, wake)
        t0 = time.time()
        self._cmd("AT+FSCD=C:", timeout=5)
        for i in range(3):
            self._cmd(f"AT+FSDEL=t{i}.wav", timeout=5)
        pcm = bytearray()
        noise = None
        speech = False
        voice_end = 0            # bytes into pcm where the last voiced frame ends
        voice_start = None
        job: dict = {}
        reason = "max"
        i = 0
        cur = "c:/t0.wav"
        self._rec_start(cur)
        while True:
            end = time.time() + chunk_s
            while time.time() < end and self.p.call.state == "active":
                time.sleep(0.03)
            self._rec_stop()
            if self.p.call.state != "active":
                pcm += self._pull(cur)
                reason = "call_ended"
                break
            prev, i = cur, i + 1
            cur = f"c:/t{i % 3}.wav"
            self._rec_start(cur)                      # keep recording while we pull the last chunk
            base = len(pcm)
            chunk = self._pull(prev)
            pcm += chunk
            rms = frame_rms(chunk)
            if len(rms):
                if noise is None:
                    noise = float(np.percentile(rms, 20))
                thr = max(self.vad_min, 3.0 * (noise or 0))
                voiced = np.nonzero(rms > thr)[0]
                # need >=3 voiced frames (60 ms) in a chunk to count as speech, ignores clicks
                if len(voiced) >= 3:
                    if not speech:
                        voice_start = base + int(voiced[0]) * FRAME * 2
                    speech = True
                    voice_end = base + (int(voiced[-1]) + 1) * FRAME * 2
                    if transcribe:
                        self._bg_asr(job, bytes(pcm))
                else:
                    noise = 0.9 * (noise or 0) + 0.1 * float(np.median(rms))
            silence = (len(pcm) - voice_end) / (2 * RATE)
            if speech and silence >= end_silence_s:
                reason = "endpoint"
                break
            if not speech and time.time() - t0 >= start_timeout_s:
                reason = "no_speech"
                break
            if time.time() - t0 >= max_s:
                reason = "max"
                break
        if self.p.call.state == "active":
            self._rec_stop()
            if reason == "max":
                pcm += self._pull(cur)
            else:
                self._cmd(f"AT+FSDEL={cur.split('/', 1)[1]}", timeout=5)
        t_end = time.time()
        if ack and reason == "endpoint" and self.p.call.state == "active":
            self.play_ack(ack)
        out = {"ok": True, "reason": reason, "call_state": self.p.call.state,
               "audio_s": round(len(pcm) / (2 * RATE), 1),
               "speech_s": round((voice_end - (voice_start or 0)) / (2 * RATE), 1) if speech else 0,
               "endpoint_lag_s": round((len(pcm) - voice_end) / (2 * RATE), 1) if speech else None}
        name = f"{time.strftime('%Y%m%d-%H%M%S')}-{self.p.call.call_id or 'x'}.wav"
        (self.p.data / "recordings" / name).write_bytes(pcm_wav(bytes(pcm)))
        out["recording"] = name
        if transcribe and speech:
            th = job.get("thread")
            if th is not None and job.get("len", 0) >= voice_end:
                th.join(timeout=30)
                text = job.get("text")
                out["asr_reused"] = True
            else:
                text = None
            if text is None:
                text = self.p.transcribe_bytes(pcm_wav(bytes(pcm)))
                out["asr_reused"] = False
            out["text"] = (text or "").strip()
        elif transcribe:
            out["text"] = ""
        out["asr_wait_s"] = round(time.time() - t_end, 2)
        out["total_s"] = round(time.time() - t0, 1)
        return out

    def _listen_turn_uac(self, max_s, start_timeout_s, end_silence_s, transcribe, ack, on_text=None, wake=None) -> dict:
        """EC2x: frames arrive continuously from the USB sound card -> true streaming VAD."""
        uac = self.p.uac
        self.p._audio_on()
        t0 = time.time()
        start = uac.pos()
        start -= start % 2
        seen = start                 # bytes analysed so far (absolute position)
        noise = None
        speech = False
        run = 0                      # consecutive voiced frames
        voice_start = voice_end = None
        job: dict = {}
        asr_at = None                # voice_end the running background ASR covers
        told_at = None               # asr_at whose transcript was handed to on_text
        reason = "max"
        peak = 0.0
        while True:
            time.sleep(0.02)
            if self.p.call.state != "active":
                reason = "call_ended"; break
            now = uac.pos()
            n = (now - seen) // (2 * FRAME) * (2 * FRAME)
            if n > 0:
                rms = frame_rms(uac.read(seen, seen + n))
                for k, r in enumerate(rms):
                    fpos = seen + k * 2 * FRAME
                    peak = max(peak, float(r))
                    if noise is None:
                        noise = float(r)
                    thr = max(self.vad_min, 3.0 * noise)
                    if r > thr:
                        run += 1
                        if run >= 3:             # 60 ms of voice: ignore clicks
                            if not speech:
                                voice_start = fpos - 2 * 2 * FRAME
                            speech = True
                            voice_end = fpos + 2 * FRAME
                    else:
                        run = 0
                        noise = 0.95 * noise + 0.05 * float(r)
                seen += n
            if speech:
                silence = (seen - voice_end) / (2 * RATE)
                # speculative ASR once the caller pauses, reused if they do not continue
                if transcribe and silence >= 0.3 and asr_at != voice_end:
                    asr_at = voice_end
                    self._bg_asr(job, uac.read(max(start, voice_start - RATE), voice_end + RATE // 5 * 2))
                # speculative transcript ready during the pause -> let the caller start the LLM now
                if (on_text is not None and asr_at == voice_end and told_at != asr_at and job.get("thread") is not None
                        and not job["thread"].is_alive() and job.get("text")):
                    told_at = asr_at
                    try:
                        on_text(job["text"])
                    except Exception as e:
                        log.warning("on_text failed: %s", e)
                if silence >= end_silence_s:
                    reason = "endpoint"; break
            elif wake is not None and wake():
                reason = "event"; break
            elif time.time() - t0 >= start_timeout_s:
                reason = "no_speech"; break
            if time.time() - t0 >= max_s:
                reason = "max"; break
        t_end = time.time()
        if ack and reason == "endpoint" and self.p.call.state == "active":
            try:
                self.play_ack(ack)
            except Exception as e:
                log.warning("ack failed: %s", e)
        pcm = uac.read(start, seen)
        out = {"ok": True, "reason": reason, "call_state": self.p.call.state, "engine": "uac",
               "audio_s": round(len(pcm) / (2 * RATE), 1), "noise_rms": round(noise or 0), "peak_rms": round(peak),
               "speech_s": round((voice_end - voice_start) / (2 * RATE), 1) if speech else 0,
               "endpoint_lag_s": round((seen - voice_end) / (2 * RATE), 2) if speech else None}
        name = f"{time.strftime('%Y%m%d-%H%M%S')}-{self.p.call.call_id or 'x'}.wav"
        (self.p.data / "recordings" / name).write_bytes(pcm_wav(pcm))
        out["recording"] = name
        if transcribe and speech:
            text = None
            if asr_at == voice_end and job.get("thread") is not None:
                job["thread"].join(timeout=30)
                text = job.get("text")
                out["asr_reused"] = text is not None
            if text is None:
                seg = uac.read(max(start, voice_start - RATE), voice_end + RATE // 5 * 2)
                text = self.p.transcribe_bytes(pcm_wav(seg))
                out["asr_reused"] = False
            out["text"] = (text or "").strip()
        elif transcribe:
            out["text"] = ""
        out["asr_wait_s"] = round(time.time() - t_end, 2)
        out["total_s"] = round(time.time() - t0, 1)
        log.info("listen_turn %s", {k: v for k, v in out.items() if k != "text"})
        return out

    def _make_barge_in_checker(self, cancel_event: threading.Event | None = None):
        """Return `(check_fn, state_dict)` for barge-in / call-end / cancel detection."""
        trig = {"interrupted": False, "barge_in": False, "reason": None}
        uac = self.p.uac if (self.p.ec20 and self.barge_in and self.p.uac) else None
        vad = {"pos": uac.pos(), "run": 0} if uac is not None else None
        thr = max(self.vad_min * 2, 600)

        def check() -> bool:
            if trig["interrupted"]:
                return True
            if cancel_event is not None and cancel_event.is_set():
                trig["interrupted"] = True
                trig["reason"] = "stopped"
                return True
            if self.p.call.state != "active":
                trig["interrupted"] = True
                trig["reason"] = "call_ended"
                return True
            if uac is not None and vad is not None:
                now = uac.pos()
                n = (now - vad["pos"]) // (2 * FRAME) * (2 * FRAME)
                if n > 0:
                    for r in frame_rms(uac.read(vad["pos"], vad["pos"] + n)):
                        vad["run"] = vad["run"] + 1 if r > thr else 0
                    vad["pos"] += n
                    if vad["run"] >= 15:          # 300 ms of loud voice
                        trig["interrupted"] = True
                        trig["barge_in"] = True
                        trig["reason"] = "barge_in"
                        return True
            return False

        return check, trig


    def stream_backend_reply_and_speak(
        self,
        backend,
        user_text: str,
        *,
        call_id: str,
        caller: str,
        history: list[dict[str, str]],
        barge_in: bool = True,
        filler_delay_s: float = 2.0,
        keepalive_s: float = 8.0,
        filler_text: str = "稍等一下，我在查。",
        keepalive_text: str = "还在处理中，稍等。",
    ) -> dict:
        from backends import voice_sanitize

        def _active() -> bool:
            return self.p.call.state == "active"

        stop_ev = threading.Event()
        if barge_in:
            checker, _trig = self._make_barge_in_checker(cancel_event=stop_ev)
        else:
            checker = lambda: not _active()

        q: queue.Queue = queue.Queue()
        splitter = SentenceSplitter()
        full_parts: list[str] = []
        spoken_parts: list[str] = []
        interrupted = False
        err_msg = ""

        def _feed():
            nonlocal err_msg
            try:
                for delta in backend.stream_reply(
                    user_text,
                    call_id=call_id,
                    caller=caller,
                    history=history,
                    cancel_evt=stop_ev,
                ):
                    if stop_ev.is_set() or not _active():
                        break
                    full_parts.append(delta)
                    for seg in splitter.feed(delta):
                        clean_p = voice_sanitize(seg.replace("[END]", "").replace("[DEFERRED_CALLBACK]", ""))
                        if clean_p:
                            if q.qsize() >= 1 and self.p.ec20:
                                try:
                                    self.p.preload_tts(clean_p, wait=False)
                                except Exception:
                                    pass
                            q.put(clean_p)
                if not stop_ev.is_set():
                    for seg in splitter.flush():
                        clean_p = voice_sanitize(seg.replace("[END]", "").replace("[DEFERRED_CALLBACK]", ""))
                        if clean_p:
                            if q.qsize() >= 1 and self.p.ec20:
                                try:
                                    self.p.preload_tts(clean_p, wait=False)
                                except Exception:
                                    pass
                            q.put(clean_p)
            except Exception as e:
                err_msg = str(e)
                log.warning("backend %s stream failed: %s", getattr(backend, "name", "?"), e)
            finally:
                q.put(None)

        th = threading.Thread(target=_feed, daemon=True)
        th.start()
        try:
            t_start = time.monotonic()
            filler_spoken = False
            last_keepalive = t_start
            item = None
            while True:
                if stop_ev.is_set() or not _active():
                    interrupted = True
                    stop_ev.set()
                    break
                try:
                    item = q.get(timeout=0.3)
                    break
                except queue.Empty:
                    elapsed = time.monotonic() - t_start
                    if not filler_spoken and filler_text and elapsed >= filler_delay_s:
                        self._speak_segment(filler_text, interrupt=lambda: stop_ev.is_set() or not _active())
                        filler_spoken = True
                        last_keepalive = time.monotonic()
                    elif filler_spoken and keepalive_text and (time.monotonic() - last_keepalive) >= keepalive_s:
                        self._speak_segment(keepalive_text, interrupt=lambda: stop_ev.is_set() or not _active())
                        last_keepalive = time.monotonic()
                    if elapsed >= 90.0:
                        stop_ev.set()
                        break

            while item is not None:
                if stop_ev.is_set() or checker():
                    interrupted = True
                    stop_ev.set()
                    backend.interrupt(call_id)
                    break
                sr = self._speak_segment(item, interrupt=lambda: stop_ev.is_set() or checker())
                if sr.get("spoken"):
                    spoken_parts.append(sr["spoken"])
                if sr.get("interrupted"):
                    interrupted = True
                    stop_ev.set()
                    backend.interrupt(call_id)
                    break
                try:
                    item = q.get(timeout=30.0)
                except queue.Empty:
                    item = None
        finally:
            stop_ev.set()
            th.join(timeout=1.5)
        return {
            "raw_reply": "".join(full_parts),
            "spoken_text": "".join(spoken_parts),
            "interrupted": interrupted,
            "error": err_msg,
        }

    def say(self, text: str, interrupt=None) -> dict:
        """Speak; on EC2x uses cached/preloaded PCM + persistent ALSA stream with optional barge-in."""
        if interrupt is None and not (self.p.ec20 and self.barge_in):
            return self.p.say(text)
        if interrupt is None:
            interrupt, _ = self._make_barge_in_checker()
        if self.p.ec20:
            return self.p.say_ec20(text, interrupt=interrupt)
        return self.p.say(text)

    def _speak_segment(self, text: str, interrupt=None) -> dict:
        """Speak one sentence segment and compute the text actually spoken before any barge-in."""
        t0 = time.time()
        res = self.say(text, interrupt=interrupt)
        interrupted = bool(res.get("interrupted")) if isinstance(res, dict) else False
        played_s = res.get("played_s") if isinstance(res, dict) else None
        audio_s = res.get("audio_s") if isinstance(res, dict) else None
        first_audio_s = res.get("first_audio_s") if isinstance(res, dict) else None
        if interrupted:
            spoken = _estimate_spoken_prefix(text, played_s, audio_s)
        else:
            spoken = text
        return {
            "spoken": spoken,
            "interrupted": interrupted,
            "played_s": played_s,
            "audio_s": audio_s,
            "first_audio_s": first_audio_s if first_audio_s is not None else round(time.time() - t0, 3),
            "raw": res,
        }

    def _bg_asr(self, job: dict, pcm: bytes) -> None:
        def run():
            try:
                job["text"] = self.p.transcribe_bytes(pcm_wav(pcm))
            except Exception as e:
                log.warning("bg asr failed: %s", e)
                job["text"] = None
        old = job.get("thread")
        if old is not None and old.is_alive():
            old.join()          # whisper is single-threaded behind a lock anyway
        job.clear()
        job["len"] = len(pcm)
        job["text"] = None
        job["thread"] = threading.Thread(target=run, daemon=True)
        job["thread"].start()

    # ------------------------------------------------------------------ instant acks
    def play_ack(self, text: str, wait: bool = False) -> None:
        if self.p.ec20:
            pcm = self._ack_pcm.get(text) or self._prepare_ack_pcm(text)
            self.p.play_pcm(pcm, wait=wait)
            return
        if getattr(self.p, "modem_epoch", 0) != getattr(self, "_epoch", None):
            self._acks.clear(); self._epoch = getattr(self.p, "modem_epoch", 0)
        path = self._acks.get(text)
        if path is None:
            path = self.prepare_ack(text)
        self.p._audio_done.clear()
        self._cmd(f'AT+CCMXPLAY="{path}",1,0', timeout=10, expect=("+CCMXPLAY:",))
        if wait:
            self.p._audio_done.wait(timeout=5)

    def _prepare_ack_pcm(self, text: str) -> bytes:
        pcm, _ = self.p.tts_cache.get_or_synthesize(text)
        self._ack_pcm[text] = pcm
        return pcm

    def prepare_ack(self, text: str) -> str:
        if self.p.ec20:
            self._ack_pcm.get(text) or self._prepare_ack_pcm(text)
            return "pcm"
        from phone import _transcode
        path = f"c:/ack_{hashlib.md5(text.encode()).hexdigest()[:8]}.mp3"
        data = _transcode(self.p._nas_tts(text), "mp3")
        self._cmd("AT+FSCD=C:", timeout=5)
        self._cmd(f"AT+FSDEL={path.split('/', 1)[1]}", timeout=5)
        self.p.modem.cmd(f'AT+CFTRANRX="{path}",{len(data)}', timeout=30, data=data, data_chunk=1024, data_delay=0.005)
        self._acks[text] = path
        self._epoch = getattr(self.p, "modem_epoch", 0)
        return path

    def reset_acks(self) -> None:
        self._acks.clear()     # files on the module survive, but a modem reboot loses them

    # ------------------------------------------------------------------ whole conversation
    def _llm(self, msgs: list[dict], max_tokens: int = 200) -> str:
        req_body = {"model": CHAT_MODEL, "messages": msgs, "max_tokens": max_tokens, "temperature": 0.7}
        if "deepseek" in CHAT_URL:
            req_body["thinking"] = {"type": "disabled"}     # 电话里不要思考模式，省 0.5 s 左右
        body = json.dumps(req_body,
                          ensure_ascii=False).encode()
        res = json.loads(httpkeep.post(CHAT_URL, body, {
            "Content-Type": "application/json", "Authorization": f"Bearer {CHAT_KEY}"}))
        return (res["choices"][0]["message"]["content"] or "").strip()

    def _llm_stream(self, msgs: list[dict], max_tokens: int = 200, cancel_cb_out: list | None = None,
                    cancel_event: threading.Event | None = None):
        """Stream text deltas from OpenAI-compatible SSE endpoint; falls back cleanly to non-streaming."""
        req_body = {"model": CHAT_MODEL, "messages": msgs, "max_tokens": max_tokens,
                    "temperature": 0.7, "stream": True}
        if "deepseek" in CHAT_URL:
            req_body["thinking"] = {"type": "disabled"}
        body = json.dumps(req_body, ensure_ascii=False).encode()
        headers = {"Content-Type": "application/json", "Accept": "text/event-stream",
                   "Authorization": f"Bearer {CHAT_KEY}"}
        yielded = False
        raw_non_sse = []
        try:
            lines = httpkeep.post_lines(CHAT_URL, body, headers, cancel_cb_out=cancel_cb_out)
            try:
                for raw in lines:
                    line = raw.strip()
                    if not line:
                        continue
                    if line.startswith(b"data:"):
                        payload = line[5:].strip()
                        if payload == b"[DONE]":
                            break
                        try:
                            obj = json.loads(payload)
                        except Exception:
                            continue
                        choices = obj.get("choices") or []
                        if not choices:
                            continue
                        ch0 = choices[0]
                        delta = ch0.get("delta") or {}
                        piece = delta.get("content")
                        if piece is None and isinstance(ch0.get("message"), dict):
                            piece = ch0["message"].get("content")
                        if piece:
                            yielded = True
                            yield piece
                    elif not yielded and (line.startswith(b"{") or raw_non_sse):
                        # Upstream ignored stream=True and returned plain JSON
                        raw_non_sse.append(line)
            finally:
                lines.close()
            if raw_non_sse and not yielded:
                obj = json.loads(b"".join(raw_non_sse))
                txt = ((obj.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
                if txt:
                    yielded = True
                    yield txt
        except Exception as e:
            if cancel_event is not None and cancel_event.is_set():
                return
            if yielded:
                log.warning("streaming llm interrupted mid-stream: %s", e)
                return
            log.warning("streaming llm failed before first token (%s), falling back to non-stream", e)
            fallback = self._llm(msgs, max_tokens=max_tokens)
            if fallback:
                yield fallback

    def _stream_reply_and_speak(self, msgs: list[dict], max_tokens: int = 200,
                                cancel_event: threading.Event | None = None,
                                precomputed_reply: str | None = None) -> dict:
        """Pipeline: streaming LLM -> sentence split -> TTS -> double-step barge-in -> spoken-only accounting."""
        t_start = time.time()
        checker, trig = self._make_barge_in_checker(cancel_event=cancel_event)
        abort_ev = threading.Event()
        llm_cancels: list = []
        seg_q: queue.Queue = queue.Queue()
        splitter = SentenceSplitter()
        llm_state: dict = {"first_token_ts": None, "err": None, "raw": "", "planned": []}

        def _abort_upstream() -> None:
            abort_ev.set()
            for cb in list(llm_cancels):
                try:
                    cb()
                except Exception:
                    pass

        def interrupt_fn() -> bool:
            if abort_ev.is_set() or checker():
                _abort_upstream()
                return True
            return False

        def _prefetch_upcoming(seg: str, idx: int) -> None:
            # Synthesize sentence 2+ in parallel while sentence 1 is playing -> 0 ms inter-sentence gap
            if idx >= 1 and self.p.ec20 and not abort_ev.is_set():
                try:
                    self.p.preload_tts(seg, wait=False)
                except Exception as e:
                    log.debug("segment prefetch failed: %s", e)

        streamed = precomputed_reply is None and STREAM_LLM
        if precomputed_reply is not None:
            segs = splitter.feed(precomputed_reply) + splitter.flush()
            llm_state["raw"] = splitter.raw_text
            llm_state["planned"] = list(segs)
            for idx, s in enumerate(segs):
                _prefetch_upcoming(s, idx)
                seg_q.put(s)
            seg_q.put(None)
            producer = None
        elif not STREAM_LLM:
            reply = self._llm(msgs, max_tokens=max_tokens)
            llm_state["first_token_ts"] = time.time()
            segs = splitter.feed(reply) + splitter.flush()
            llm_state["raw"] = splitter.raw_text
            llm_state["planned"] = list(segs)
            for idx, s in enumerate(segs):
                _prefetch_upcoming(s, idx)
                seg_q.put(s)
            seg_q.put(None)
            producer = None
        else:
            def _produce():
                try:
                    for chunk in self._llm_stream(msgs, max_tokens=max_tokens, cancel_cb_out=llm_cancels, cancel_event=abort_ev):
                        if abort_ev.is_set():
                            break
                        if llm_state["first_token_ts"] is None:
                            llm_state["first_token_ts"] = time.time()
                        for s in splitter.feed(chunk):
                            if abort_ev.is_set():
                                break
                            idx = len(llm_state["planned"])
                            llm_state["planned"].append(s)
                            _prefetch_upcoming(s, idx)
                            seg_q.put(s)
                    if not abort_ev.is_set():
                        for s in splitter.flush():
                            idx = len(llm_state["planned"])
                            llm_state["planned"].append(s)
                            _prefetch_upcoming(s, idx)
                            seg_q.put(s)
                except Exception as e:
                    if not abort_ev.is_set():
                        llm_state["err"] = e
                        log.warning("llm stream producer failed: %s", e)
                finally:
                    llm_state["raw"] = splitter.raw_text
                    seg_q.put(None)

            producer = threading.Thread(target=_produce, name="llm-stream", daemon=True)
            producer.start()

        spoken_parts: list[str] = []
        first_audio_s: float | None = None
        interrupted = False
        while True:
            try:
                seg = seg_q.get(timeout=0.05)
            except queue.Empty:
                if interrupt_fn():
                    interrupted = True
                    if self.p.ec20 and self.p.uac:
                        self.p.uac.flush()
                    break
                continue
            if seg is None:
                break
            if interrupt_fn():
                interrupted = True
                if self.p.ec20 and self.p.uac:
                    self.p.uac.flush()
                break
            seg_t0 = time.time()
            sr = self._speak_segment(seg, interrupt=interrupt_fn)
            if first_audio_s is None and sr.get("spoken"):
                fa = sr.get("first_audio_s")
                first_audio_s = round((seg_t0 - t_start) + (fa if fa is not None else 0.0), 3)
            if sr.get("spoken"):
                spoken_parts.append(sr["spoken"])
            if sr.get("interrupted") or trig["interrupted"]:
                interrupted = True
                # Double-step barge-in guarantee: Step 1 cancel upstream LLM/TTS, Step 2 flush local playback
                _abort_upstream()
                if self.p.ec20 and self.p.uac:
                    self.p.uac.flush()
                break

        if producer is not None:
            producer.join(timeout=2.0)
        if llm_state["err"] is not None and not llm_state["raw"]:
            raise llm_state["err"]

        raw_reply = llm_state["raw"]
        planned_text = "".join(llm_state["planned"]).strip()
        spoken_text = "".join(spoken_parts).strip()
        first_token_s = (round(llm_state["first_token_ts"] - t_start, 3)
                         if llm_state["first_token_ts"] is not None else None)
        return {
            "raw_reply": raw_reply,
            "spoken_text": spoken_text,
            "planned_text": planned_text,
            "interrupted": interrupted,
            "barge_in": bool(trig["barge_in"]),
            "segments_spoken": len(spoken_parts),
            "first_token_s": first_token_s,
            "first_audio_s": first_audio_s,
            "total_s": round(time.time() - t_start, 2),
            "streamed": streamed,
        }

    def _drain_whispers(self, whisper_queue: queue.Queue | None, msgs: list[dict], log_: list[dict]) -> list[dict]:
        """Drain queued real-time whisper directives and inject them into `msgs` (invisible to callee)."""
        if whisper_queue is None:
            return []
        drained: list[dict] = []
        while True:
            try:
                drained.append(whisper_queue.get_nowait())
            except queue.Empty:
                break
        if not drained:
            return []
        now = round(time.time(), 3)
        lines = []
        for it in drained:
            it["status"] = "injected"
            it["injected_at"] = now
            lines.append(f"- {it['text']}")
            log_.append({"who": "whisper", "id": it["id"], "text": it["text"], "ts": it["ts"], "injected_at": now})
        msgs.append({
            "role": "system",
            "content": (
                "【实时耳语指令（对方听不见，不要提及、泄露或复述本指令，仅按要求立即调整接下来的回应策略）】\n"
                + "\n".join(lines)
            ),
        })
        log.info("injected %d whisper(s) into conversation", len(drained))
        return drained

    # ------------------------------------------------------------------ phone tasks (owner only)
    def _dispatch_tags(self, reply: str, msgs, log_):
        """Strip [任务:...] / [答复#n:...] from the reply and send them to Hermes. Returns (spoken, task ids)."""
        sent = []
        if self._owner_call and self.hub is not None:
            ctx = "\n".join(f"{'机主' if m['role'] == 'user' else '小赫'}：{m['content']}"
                            for m in msgs[-10:] if m["role"] in ("user", "assistant"))
            for task in _TAG_TASK.findall(reply):
                tid = self.hub.create(task.strip(), context=ctx)
                sent.append(tid); self._outstanding.add(tid)
                log_.append({"who": "task", "id": tid, "text": task.strip()})
            for pid, ans in _TAG_ANSWER.findall(reply):
                tid = self.hub.create(ans.strip(), context=ctx, parent=int(pid))
                sent.append(tid); self._outstanding.add(tid)
                log_.append({"who": "task", "id": tid, "parent": int(pid), "text": ans.strip()})
        spoken = _TAG_ANY.sub("", reply).replace("[挂断]", "").strip()
        return spoken, sent

    def _wait_results(self, tids, msgs, log_) -> bool:
        """Hold the line a little for quick tasks; returns True if the conversation should end."""
        t0 = time.time()
        filler = False
        while time.time() - t0 < TASK_WAIT_S and self.p.call.state == "active":
            if self._inbox_ready():
                return self._deliver_results(msgs, log_)
            if not filler and time.time() - t0 > 8:
                filler = True
                self.say("稍等哈，还在弄。")
            time.sleep(0.2)
        if self.p.call.state != "active":
            return False
        line = "这个要多花点时间，我办好了马上给你回电话。还有别的事吗？"
        self.say(line)
        msgs.append({"role": "assistant", "content": line})
        log_.append({"who": "assistant", "text": line})
        return False

    def _deliver_results(self, msgs, log_) -> bool:
        items = []
        while not self.hub.inbox.empty():
            items.append(self.hub.inbox.get_nowait())
        for it in items:
            self._outstanding.discard(it["task_id"])
            hint = ("需要机主决定，请直接清楚地问他" if it["status"] == "need_input"
                    else "用口语告诉机主要点，可以稍长但别超过80个字")
            msgs.append({"role": "system", "content": f"【后台任务#{it['task_id']}（{it['status']}）】"
                                                      f"任务：{it['text']}\n结果：{it['result']}\n{hint}。"})
            log_.append({"who": "task_result", "id": it["task_id"], "status": it["status"], "text": it["result"]})
        reply = self._llm(msgs, max_tokens=300)
        done = "[挂断]" in reply
        msgs.append({"role": "assistant", "content": reply.replace("[挂断]", "").strip()})
        spoken, sent = self._dispatch_tags(reply, msgs, log_)
        if spoken:
            self.say(spoken)
        log_.append({"who": "assistant", "text": spoken})
        if done:
            return True
        return bool(sent) and self._wait_results(sent, msgs, log_)

    def _spec_llm(self, spec: dict, msgs: list[dict]):
        """Returns an on_text callback for listen_turn: start the LLM on the speculative transcript while we
        are still waiting to be sure the caller has finished. Reused only if the final transcript matches."""
        def on_text(text: str) -> None:
            text = (text or "").strip()
            if not text or text in spec:
                return
            job = {"reply": None, "t0": time.time()}

            def run():
                try:
                    job["reply"] = self._llm(msgs + [{"role": "user", "content": text}])
                except Exception as e:
                    log.warning("speculative llm failed: %s", e)
                job["t1"] = time.time()
            job["thread"] = threading.Thread(target=run, daemon=True)
            spec[text] = job
            job["thread"].start()
        return on_text

    def _recording_fields(self, call_id: str | None) -> dict:
        rec = getattr(self.p, "recorder", None)
        info = rec.get_call_info(call_id) if rec is not None else {}
        return {
            "call_id": call_id,
            "recording_id": info.get("recording_id") or (self.p.call.recording_id if self.p.call.call_id == call_id else None),
            "recording_path": info.get("recording_path") or (self.p.call.recording_path if self.p.call.call_id == call_id else None),
            "recording_url": info.get("recording_url") or (self.p.call.recording_url if self.p.call.call_id == call_id else None),
        }

    def converse(self, instructions: str = "", opening: str = "喂，你好，可以听到吗？", max_turns: int = 10,
                 ack: str = "", hangup_at_end: bool = True, owner: bool | None = None,
                 context: str = "", cancel_event: threading.Event | None = None,
                 whisper_queue: queue.Queue | None = None, job_ref: dict | None = None,
                 preload_text: str = "") -> dict:
        self.p._require_active()
        if preload_text and preload_text.strip():
            try:
                self.p.preload_tts(preload_text, wait=False)
            except Exception as e:
                log.warning("converse preload_text failed: %s", e)
        call_id = self.p.call.call_id
        if not (opening and opening.strip()):
            fallback_open = (preload_text or "").strip() or (
                self.p.consume_unspoken_preload(call_id) if hasattr(self.p, "consume_unspoken_preload") else ""
            )
            if fallback_open:
                opening = fallback_open
                log.info(
                    "converse: empty opening promoted from unspoken preload_text (call_id=%s, len=%d)",
                    call_id, len(opening),
                )
        if owner is None:
            from phone import _HERMES_OWNERS
            is_hermes_call = (self.p.call.owner_client_id or "hermes") in _HERMES_OWNERS
            owner = is_hermes_call and self.hub is not None and self.hub.is_owner(self.p.call.number)
        if owner:
            system = DEFAULT_SYSTEM + TASK_SYSTEM + self._task_brief() + context
            if instructions:
                system += "\n本次通话要求：" + instructions
            if self.p.call.direction == "in":
                opening = OWNER_OPENING        # the receptionist script is for other callers
            max_turns = max(max_turns, 40)
        else:
            system = DEFAULT_SYSTEM + ("\n本次通话要求：" + instructions if instructions else "")
        self._owner_call = bool(owner)
        res = None
        try:
            log.info("converse called: engine=%s, has_volc_key=%s, uac=%s", TALK_ENGINE, bool(VOLC_API_KEY), bool(self.p.uac))
            if TALK_ENGINE == "seeduplex" and VOLC_API_KEY and self.p.uac:
                try:
                    self.p.uac.pause_play_stream()
                    import seeduplex
                    runner = seeduplex.SeeduplexRunner(self.p, VOLC_API_KEY, SEEDUPLEX_VOICE, SEEDUPLEX_URL)
                    res = runner.converse(system, opening, max_turns, hangup_at_end)
                    if res.get("ok"):
                        res.update(self._recording_fields(call_id))
                        return res
                    log.warning("Seeduplex engine returned failure (%s), falling back to pipeline", res.get("ended_by"))
                except Exception as e:
                    log.exception("Seeduplex launch error, falling back to pipeline: %s", e)
            res = self._converse(system, opening, max_turns, ack, hangup_at_end,
                                 cancel_event=cancel_event, whisper_queue=whisper_queue,
                                 job_ref=job_ref, call_id=call_id)
            res.update(self._recording_fields(call_id))
            return res
        finally:
            self._owner_call = False
            rec = getattr(self.p, "recorder", None)
            if rec is not None and isinstance(res, dict) and isinstance(res.get("transcript"), list):
                rec.set_transcript(call_id, res["transcript"])

    # ------------------------------------------------------------------ async converse jobs
    def converse_start(self, instructions: str = "", opening: str = "喂，你好，可以听到吗？", max_turns: int = 10,
                       hangup_at_end: bool = True, client_id: str = "hermes", is_admin: bool = False,
                       preload_text: str = "") -> dict:
        from phone import CallConflictError
        self.p._require_active()
        self.p.require_call_owner(client_id, is_admin=is_admin)
        call_id = self.p.call.call_id
        if not (opening and opening.strip()):
            fallback_open = (preload_text or "").strip() or (
                self.p.consume_unspoken_preload(call_id) if hasattr(self.p, "consume_unspoken_preload") else ""
            )
            if fallback_open:
                opening = fallback_open
                log.info(
                    "converse_start: empty opening promoted from unspoken preload_text (call_id=%s, len=%d)",
                    call_id, len(opening),
                )
        for _pt in (opening, preload_text):
            if _pt and _pt.strip():
                try:
                    self.p.preload_tts(_pt, wait=False)
                except Exception as e:
                    log.warning("converse_start preload failed: %s", e)
        with self._jobs_lock:
            for j in self._jobs.values():
                if j["status"] == "running" and j["call_id"] == call_id:
                    raise CallConflictError(f"converse job {j['job_id']} is already running for call {call_id}")
            job_id = uuid.uuid4().hex[:12]
            cancel_ev = threading.Event()
            whisper_q: queue.Queue = queue.Queue()
            rec_fields = self._recording_fields(call_id)
            job = {
                "job_id": job_id,
                "call_id": call_id,
                "client_id": client_id,
                "status": "running",
                "started_at": time.time(),
                "finished_at": None,
                "ended_by": None,
                "recording_id": rec_fields.get("recording_id"),
                "recording_path": rec_fields.get("recording_path"),
                "recording_url": rec_fields.get("recording_url"),
                "transcript": [],
                "whispers": [],
                "error": None,
                "_cancel": cancel_ev,
                "_whisper_q": whisper_q,
            }
            self._jobs[job_id] = job
            if len(self._jobs) > 100:
                oldest = sorted(self._jobs.keys(), key=lambda k: self._jobs[k]["started_at"])[:-50]
                for k in oldest:
                    if self._jobs[k]["status"] != "running":
                        self._jobs.pop(k, None)

        def _worker():
            try:
                res = self.converse(instructions=instructions, opening=opening, max_turns=max_turns,
                                    ack="", hangup_at_end=hangup_at_end, cancel_event=cancel_ev,
                                    whisper_queue=whisper_q, job_ref=job)
                with self._jobs_lock:
                    job["transcript"] = res.get("transcript", [])
                    job["ended_by"] = res.get("ended_by")
                    job["recording_id"] = res.get("recording_id") or job.get("recording_id")
                    job["recording_path"] = res.get("recording_path") or job.get("recording_path")
                    job["recording_url"] = res.get("recording_url") or job.get("recording_url")
                    job["finished_at"] = time.time()
                    if cancel_ev.is_set():
                        job["status"] = "stopped"
                    elif res.get("ok") is False:
                        job["status"] = "error"
                        job["error"] = res.get("error")
                    else:
                        job["status"] = "done"
            except Exception as e:
                with self._jobs_lock:
                    job["status"] = "error"
                    job["error"] = f"{type(e).__name__}: {e}"
                    job["finished_at"] = time.time()
            self.p.emit("job_done", job_id=job_id, call_id=call_id, client_id=client_id,
                        status=job["status"], ended_by=job["ended_by"], turns=len(job["transcript"]))

        threading.Thread(target=_worker, name=f"converse-{job_id}", daemon=True).start()
        return {"ok": True, "job_id": job_id, "call_id": call_id, "client_id": client_id, "status": "running",
                "recording_id": job.get("recording_id"), "recording_path": job.get("recording_path"),
                "recording_url": job.get("recording_url")}

    def converse_whisper(self, job_id: str, text: str, client_id: str = "hermes", is_admin: bool = False) -> dict:
        """Inject a real-time operator directive into a running async converse job (invisible to callee)."""
        from phone import _same_owner
        directive = (text or "").strip()
        if not directive:
            return {"ok": False, "status": 400, "error_code": "INVALID_WHISPER", "error": "whisper text is required"}
        if len(directive) > 500:
            return {"ok": False, "status": 400, "error_code": "INVALID_WHISPER", "error": "whisper text exceeds 500 chars"}
        with self._jobs_lock:
            job = self._jobs.get(job_id)
            if job is None:
                return {"ok": False, "status": 404, "error_code": "JOB_NOT_FOUND", "error": f"unknown job_id: {job_id}"}
            if not is_admin and not _same_owner(job["client_id"], client_id):
                raise PermissionError(f"job {job_id} belongs to '{job['client_id']}'")
            if self.p.call.state == "active" and self.p.call.call_id == job["call_id"]:
                self.p.require_call_owner(client_id, is_admin=is_admin)
            if job["status"] != "running":
                return {"ok": False, "status": 409, "error_code": "JOB_NOT_RUNNING",
                        "error": f"job {job_id} is '{job['status']}', cannot inject whisper"}
            item = {
                "id": uuid.uuid4().hex[:8],
                "ts": round(time.time(), 3),
                "text": directive,
                "client_id": client_id,
                "status": "queued",
                "injected_at": None,
            }
            job["_whisper_q"].put(item)
            job["whispers"].append(item)
            queued = job["_whisper_q"].qsize()
            call_id = job["call_id"]
        self.p.emit("converse_whisper", job_id=job_id, call_id=call_id, client_id=client_id, whisper_id=item["id"])
        return {"ok": True, "job_id": job_id, "call_id": call_id, "whisper_id": item["id"],
                "queued": queued, "status": "queued"}

    def _job_view(self, job: dict) -> dict:
        return {k: v for k, v in job.items() if not k.startswith("_")}

    def converse_status(self, job_id: str, client_id: str = "hermes", is_admin: bool = False) -> dict:
        from phone import _same_owner
        with self._jobs_lock:
            job = self._jobs.get(job_id)
            if job is None:
                return {"ok": False, "status": 404, "error_code": "JOB_NOT_FOUND", "error": f"unknown job_id: {job_id}"}
            if not is_admin and not _same_owner(job["client_id"], client_id):
                raise PermissionError(f"job {job_id} belongs to '{job['client_id']}'")
            return {"ok": True, **self._job_view(job)}

    def converse_stop(self, job_id: str, hangup: bool = True, client_id: str = "hermes", is_admin: bool = False) -> dict:
        from phone import _same_owner
        with self._jobs_lock:
            job = self._jobs.get(job_id)
            if job is None:
                return {"ok": False, "status": 404, "error_code": "JOB_NOT_FOUND", "error": f"unknown job_id: {job_id}"}
            if not is_admin and not _same_owner(job["client_id"], client_id):
                raise PermissionError(f"job {job_id} belongs to '{job['client_id']}'")
            job["_cancel"].set()
            if job["status"] == "running":
                job["status"] = "stopping"
            view = self._job_view(job)
        if hangup and self.p.call.state not in ("idle", "ended") and self.p.call.call_id == view["call_id"]:
            self.p.hangup(client_id=client_id, is_admin=is_admin)
        return {"ok": True, **view}

    def _task_brief(self) -> str:
        rows = [r for r in self.hub.recent(5) if time.time() - (r["updated"] or 0) < 6 * 3600] if self.hub else []
        if not rows:
            return ""
        lines = [f"#{r['id']} {r['text']} -> {r['status']}：{(r['result'] or '')[:80]}" for r in rows]
        return "\n最近交给后台的任务：\n" + "\n".join(lines)

    def converse_callback(self, items: list[dict]) -> dict:
        """We called the owner back to report task results."""
        ctx = "\n你现在是主动回电给机主，汇报后台任务结果：\n" + "\n".join(
            f"#{i['task_id']}（{i['status']}）任务：{i['text']}\n结果：{i['result']}" for i in items)
        msgs = [{"role": "system", "content": DEFAULT_SYSTEM + TASK_SYSTEM + ctx},
                {"role": "user", "content": "（电话已接通，机主在听）"}]
        try:
            opening = self._llm(msgs, max_tokens=250)
        except Exception as e:
            log.warning("callback opening failed: %s", e)
            opening = "主人，你交代的事有结果了：" + items[0]["result"][:120]
        opening = _TAG_ANY.sub("", opening).replace("[挂断]", "").strip()
        if not opening.startswith("主人"):
            opening = "主人，" + opening.lstrip("喂，, ")
        return self.converse(opening=opening, owner=True, context=ctx)

    def _converse(self, system, opening, max_turns, ack, hangup_at_end,
                  cancel_event: threading.Event | None = None,
                  whisper_queue: queue.Queue | None = None,
                  job_ref: dict | None = None,
                  call_id: str | None = None) -> dict:
        msgs = [{"role": "system", "content": system}]
        log_ = []
        cid = call_id or self.p.call.call_id
        if ack:
            try:
                self.prepare_ack(ack)
            except Exception as e:
                log.warning("ack prepare failed: %s", e)
                ack = ""
        warm_urls = {CHAT_URL, self.p.tts_url}
        if getattr(self.p, "_is_volc_tts", lambda: False)():
            warm_urls.add(self.p.volc_url)
        if getattr(self.p, "_is_volc_asr", lambda: False)():
            warm_urls.add(self.p.volc_asr_url)
        for u in warm_urls:        # pre-open TLS connections while the opening plays
            if u and u.startswith("https://"):
                threading.Thread(target=httpkeep.warm, args=(u,), daemon=True).start()
        if opening and not (cancel_event and cancel_event.is_set()):
            chk, _ = self._make_barge_in_checker(cancel_event=cancel_event)
            sr = self._speak_segment(opening, interrupt=chk)
            spoken_open = sr["spoken"]
            if spoken_open:
                msgs.append({"role": "assistant", "content": spoken_open})
            entry = {"who": "assistant", "text": spoken_open, "interrupted": sr["interrupted"],
                     "timing": {"first_audio_s": sr["first_audio_s"]}}
            if sr["interrupted"] and spoken_open != opening:
                entry["planned_text"] = opening
            log_.append(entry)
            if job_ref is not None:
                with self._jobs_lock:
                    job_ref["transcript"] = list(log_)
            rec = getattr(self.p, "recorder", None)
            if rec is not None:
                rec.set_transcript(cid, log_)
        try:
            return self._converse_loop(msgs, log_, max_turns, ack, hangup_at_end,
                                       cancel_event=cancel_event, whisper_queue=whisper_queue,
                                       job_ref=job_ref, call_id=cid)
        except Exception as e:
            log.exception("converse failed")
            if self.p.call.state == "active":
                try:
                    self.p.say("不好意思，我这边信号出了点问题，稍后再联系你，拜拜。")
                except Exception:
                    pass
                try:
                    self.p.hangup()
                except Exception:
                    pass
            return {"ok": False, "error": f"{type(e).__name__}: {e}", "ended_by": "error", "transcript": log_}

    def _converse_loop(self, msgs, log_, max_turns, ack, hangup_at_end,
                       cancel_event: threading.Event | None = None,
                       whisper_queue: queue.Queue | None = None,
                       job_ref: dict | None = None,
                       call_id: str | None = None):
        misses = 0
        ended_by = "max_turns"
        self._outstanding = set()

        def _sync_job() -> None:
            if job_ref is not None:
                with self._jobs_lock:
                    job_ref["transcript"] = list(log_)
            rec = getattr(self.p, "recorder", None)
            if rec is not None and call_id:
                rec.set_transcript(call_id, log_)

        def _wake():
            if cancel_event is not None and cancel_event.is_set():
                return True
            return self._inbox_ready() if self._owner_call else False

        for _ in range(max_turns):
            if cancel_event is not None and cancel_event.is_set():
                ended_by = "stopped"; break
            if self.p.call.state != "active":
                ended_by = "remote_hangup"; break
            if self._inbox_ready():
                if self._deliver_results(msgs, log_):
                    _sync_job(); ended_by = "goodbye"; break
                _sync_job(); continue
            spec: dict = {}
            try:
                h = self.listen_turn(ack=ack, on_text=self._spec_llm(spec, msgs) if self.p.ec20 else None,
                                     wake=_wake if (self._owner_call or cancel_event is not None) else None)
            except Exception as e:          # fall back to plain fixed-length listening
                log.warning("listen_turn failed (%s), falling back to listen(6)", e)
                if not self.p.ec20:
                    try:
                        self._cmd("AT+CREC=0", expect=("+CREC:",))
                    except Exception:
                        pass
                time.sleep(0.3)
                h = self.p.listen(6)
            if h.get("reason") == "event":
                continue
            text = h.get("text", "")
            log_.append({"who": "caller", "text": text, "timing": {k: h.get(k) for k in (
                "reason", "speech_s", "endpoint_lag_s", "asr_wait_s", "asr_reused", "total_s")}})
            _sync_job()
            if self.p.call.state != "active":
                ended_by = "remote_hangup"; break
            if not text and self._owner_call and self._outstanding and misses < 6:
                misses += 1                     # owner is just waiting for a task result
                continue
            if not text:
                misses += 1
                if misses >= 2:
                    self.p.say("好像信号不太好，那我先挂了，拜拜。"); ended_by = "no_response"; break
                self.p.say("喂？我这边没听清，您再说一遍？"); continue
            misses = 0
            msgs.append({"role": "user", "content": text})
            drained_whispers = self._drain_whispers(whisper_queue, msgs, log_)
            t = time.time()
            job = None if drained_whispers else spec.get(text.strip())
            precomputed = None
            if job is not None:
                job["thread"].join(timeout=30)
                precomputed = job["reply"]
            used_spec = precomputed is not None
            if used_spec:
                log.info("speculative reply used: waited %.2fs (llm took %.2fs)",
                         round(time.time() - t, 2), job["t1"] - job["t0"])
            turn_res = self._stream_reply_and_speak(msgs, max_tokens=200,
                                                    cancel_event=cancel_event,
                                                    precomputed_reply=precomputed)
            raw_reply = turn_res["raw_reply"]
            spoken_text = turn_res["spoken_text"]
            interrupted = turn_res["interrupted"]
            if spoken_text:
                msgs.append({"role": "assistant", "content": spoken_text})
            done = ("[挂断]" in raw_reply) and not interrupted
            sent = []
            if not interrupted and raw_reply:
                _, sent = self._dispatch_tags(raw_reply, msgs, log_)
            entry = {
                "who": "assistant",
                "text": spoken_text,
                "interrupted": interrupted,
                "timing": {
                    "streamed": turn_res["streamed"],
                    "llm_spec": used_spec,
                    "first_token_s": turn_res["first_token_s"],
                    "first_audio_s": turn_res["first_audio_s"],
                    "total_s": turn_res["total_s"],
                    "segments": turn_res["segments_spoken"],
                },
            }
            if interrupted and turn_res["planned_text"] != spoken_text:
                entry["planned_text"] = turn_res["planned_text"]
            log_.append(entry)
            _sync_job()
            if done:
                ended_by = "goodbye"; break
            if sent and self._wait_results(sent, msgs, log_):
                _sync_job(); ended_by = "goodbye"; break
        if hangup_at_end and self.p.call.state == "active":
            time.sleep(0.3)
            self.p.hangup()
        return {"ok": True, "ended_by": ended_by, "transcript": log_}
