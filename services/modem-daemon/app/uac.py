"""Real-time call audio over the Quectel EC2x USB sound card (UAC).

After AT+QPCMV=1,2 the module routes call audio to its USB audio interface:
  * capture  = what the far end says   (8 kHz / 16-bit / mono)
  * playback = what the far end hears  (8 kHz / 16-bit / mono)

Both capture (`arecord`) and playback (`aplay`) stay open as persistent ALSA
streams for the entire active call:
  * Eliminates the 0.3-1.0 s ALSA reopen/buffering delay before every utterance.
  * A 20 ms pacing loop feeds queued speech PCM when active and silence frames
    when idle, keeping EC20CEHDLG continuously clocked without xruns.
  * Barge-in / flush clears the in-memory speech queue immediately without
    killing `aplay`, so the next utterance starts in <40 ms.
"""
from __future__ import annotations

import array
import logging
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger("uac")

RATE = 8000
BYTES_PER_S = RATE * 2
KEEP_S = 180                      # rolling capture buffer
FRAME_S = 0.02                    # 20 ms playback pacing
FRAME_BYTES = int(BYTES_PER_S * FRAME_S)   # 320 bytes
SILENCE_FRAME = b"\x00" * FRAME_BYTES
PLAY_BUFFER_US = int(os.environ.get("UAC_PLAY_BUFFER_US", "80000"))
PLAY_PERIOD_US = int(os.environ.get("UAC_PLAY_PERIOD_US", "20000"))
FADE_IN_SAMPLES = 40              # 5 ms linear ramp @ 8 kHz to prevent start-of-utterance click


def _fade_in_pcm(pcm: bytes, start_idx: int = 0, total_samples: int = FADE_IN_SAMPLES) -> tuple[bytes, int]:
    """Apply a linear fade-in ramp across the first `total_samples` int16 samples."""
    if start_idx >= total_samples or len(pcm) < 2:
        return pcm, start_idx
    arr = array.array("h")
    arr.frombytes(pcm)
    k = min(len(arr), total_samples - start_idx)
    for i in range(k):
        arr[i] = int(arr[i] * ((start_idx + i) / total_samples))
    return arr.tobytes(), start_idx + k


def find_card() -> str | None:
    want = os.environ.get("UAC_CARD", "").strip()
    if want:
        return want
    # Docker masks /proc/asound, so ask ALSA itself: "card 2: EC20CEHDLG [EC20-CE-HDLG], device 0: ..."
    try:
        txt = subprocess.run(["aplay", "-l"], capture_output=True, text=True, timeout=10).stdout
    except Exception:
        txt = ""
    for m in re.finditer(r"^card \d+: (\S+) \[([^\]]*)\]", txt, re.M):
        if re.search(r"EC2|EG2|EG9|Quectel|Android", m.group(1) + " " + m.group(2), re.I):
            return m.group(1)
    return None


@dataclass
class _PlayJob:
    buf: bytearray = field(default_factory=bytearray)
    eof: bool = False
    cancelled: bool = False
    done: threading.Event = field(default_factory=threading.Event)
    first_ts: float | None = None
    played_bytes: int = 0
    total_bytes: int = 0


class UacAudio:
    def __init__(self, card: str):
        self.card = card
        self.dev = f"plughw:CARD={card},DEV=0"
        self._lock = threading.Lock()
        self._buf = bytearray()
        self._base = 0                # absolute byte position of _buf[0]
        self._rec: subprocess.Popen | None = None

        self._play: subprocess.Popen | None = None
        self._play_lock = threading.Lock()
        self._play_alive = threading.Event()
        self._play_thread: threading.Thread | None = None
        self._job: _PlayJob | None = None
        self.playing = threading.Event()

        self._recorder_lock = threading.Lock()
        self._recorder = None

    def set_recorder(self, recorder) -> None:
        """Attach or detach an active CallRecordingSession for in-process dual-track PCM tapping."""
        with self._recorder_lock:
            self._recorder = recorder

    def _notify_capture(self, chunk: bytes) -> None:
        with self._recorder_lock:
            rec = self._recorder
        if rec is not None:
            try:
                rec.on_capture(chunk)
            except Exception as e:
                log.warning("recorder capture tap failed: %s", e)

    def notify_playback(self, chunk: bytes) -> None:
        """Forward uplink 8 kHz s16le mono PCM to the attached call recorder (right channel)."""
        with self._recorder_lock:
            rec = self._recorder
        if rec is not None:
            try:
                rec.on_playback(chunk)
            except Exception as e:
                log.warning("recorder playback tap failed: %s", e)

    def notify_playback_clear(self) -> None:
        """Notify the attached call recorder that queued playback was flushed/interrupted."""
        with self._recorder_lock:
            rec = self._recorder
        if rec is not None:
            try:
                rec.on_playback_clear()
            except Exception as e:
                log.warning("recorder playback clear failed: %s", e)

    # ------------------------------------------------------------------ capture + persistent playback lifecycle
    def start(self) -> None:
        self.stop()
        with self._lock:
            self._buf.clear()
            self._base = 0
        self._rec = subprocess.Popen(
            ["arecord", "-q", "-D", self.dev, "-f", "S16_LE", "-r", str(RATE), "-c", "1", "-t", "raw",
             "--buffer-time=200000", "--period-time=20000"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        threading.Thread(target=self._reader, args=(self._rec,), name="uac-rec", daemon=True).start()
        self._ensure_play_stream()
        log.info("capture + persistent playback started on %s", self.dev)

    def _spawn_aplay(self) -> subprocess.Popen:
        return subprocess.Popen(
            ["aplay", "-q", "-D", self.dev, "-f", "S16_LE", "-r", str(RATE), "-c", "1", "-t", "raw",
             f"--buffer-time={PLAY_BUFFER_US}", f"--period-time={PLAY_PERIOD_US}"],
            stdin=subprocess.PIPE, stderr=subprocess.PIPE)

    def _kill_proc(self, p: subprocess.Popen | None) -> None:
        if p is None:
            return
        try:
            if p.stdin:
                p.stdin.close()
        except Exception:
            pass
        if p.poll() is None:
            try:
                p.terminate()
                p.wait(timeout=1.0)
            except Exception:
                try:
                    p.kill()
                    p.wait(timeout=1.0)
                except Exception:
                    pass

    def _ensure_play_stream(self) -> None:
        with self._play_lock:
            if self._play_alive.is_set() and self._play_thread is not None and self._play_thread.is_alive():
                return
            self._play_alive.set()
            if self._play is None or self._play.poll() is not None:
                try:
                    self._play = self._spawn_aplay()
                except Exception as e:
                    log.warning("failed to start persistent aplay on %s: %s", self.dev, e)
                    self._play = None
            th = threading.Thread(target=self._play_loop, name="uac-play", daemon=True)
            self._play_thread = th
            th.start()

    def _play_loop(self) -> None:
        next_tick = time.monotonic()
        while self._play_alive.is_set():
            with self._play_lock:
                proc = self._play
                if proc is None or proc.poll() is not None:
                    if not self._play_alive.is_set():
                        break
                    try:
                        proc = self._spawn_aplay()
                        self._play = proc
                    except Exception as e:
                        log.warning("aplay respawn failed: %s", e)
                        proc = None

            if proc is None or proc.stdin is None:
                time.sleep(0.05)
                next_tick = time.monotonic()
                continue

            out_frame = SILENCE_FRAME
            tap_bytes = b""
            finished_job: _PlayJob | None = None

            with self._play_lock:
                job = self._job
                if job is not None:
                    if job.cancelled:
                        self._job = None
                        self.playing.clear()
                        finished_job = job
                    elif len(job.buf) >= FRAME_BYTES:
                        tap_bytes = bytes(job.buf[:FRAME_BYTES])
                        del job.buf[:FRAME_BYTES]
                        out_frame = tap_bytes
                        if job.first_ts is None:
                            job.first_ts = time.time()
                        job.played_bytes += len(tap_bytes)
                        if job.eof and not job.buf:
                            self._job = None
                            self.playing.clear()
                            finished_job = job
                    elif job.eof:
                        if job.buf:
                            tap_bytes = bytes(job.buf)
                            job.buf.clear()
                            out_frame = tap_bytes + b"\x00" * (FRAME_BYTES - len(tap_bytes))
                            if job.first_ts is None:
                                job.first_ts = time.time()
                            job.played_bytes += len(tap_bytes)
                        self._job = None
                        self.playing.clear()
                        finished_job = job
                    # else: streaming job waiting for more chunks -> feed silence to prevent xrun

            try:
                proc.stdin.write(out_frame)
                proc.stdin.flush()
                if tap_bytes:
                    self.notify_playback(tap_bytes)
            except (BrokenPipeError, OSError, ValueError) as e:
                if self._play_alive.is_set():
                    log.warning("persistent aplay pipe broke (%s), will respawn", e)
                with self._play_lock:
                    if self._play is proc:
                        self._play = None
                self._kill_proc(proc)
                if finished_job is not None:
                    finished_job.done.set()
                continue

            if finished_job is not None:
                finished_job.done.set()

            next_tick += FRAME_S
            now = time.monotonic()
            sleep_s = next_tick - now
            if sleep_s > 0:
                time.sleep(sleep_s)
            elif now - next_tick > 0.08:
                next_tick = now

        # Tear down on exit
        with self._play_lock:
            job, self._job = self._job, None
            proc, self._play = self._play, None
            self.playing.clear()
        if job is not None:
            job.cancelled = True
            job.buf.clear()
            job.done.set()
        self._kill_proc(proc)

    def pause_play_stream(self) -> None:
        """Close the persistent aplay handle (e.g. when call ends or an external player needs the device)."""
        self.stop_play()
        self._play_alive.clear()
        with self._play_lock:
            proc, self._play = self._play, None
            th, self._play_thread = self._play_thread, None
        self._kill_proc(proc)
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=1.5)

    def _reader(self, proc: subprocess.Popen) -> None:
        out = proc.stdout
        while True:
            chunk = out.read(640)            # 40 ms
            if not chunk:
                break
            with self._lock:
                self._buf += chunk
                extra = len(self._buf) - KEEP_S * BYTES_PER_S
                if extra > 0:
                    del self._buf[:extra]
                    self._base += extra
            self._notify_capture(chunk)
        err = (proc.stderr.read() or b"").decode(errors="replace").strip()
        if err and proc is self._rec:
            log.warning("arecord ended: %s", err[:300])

    def running(self) -> bool:
        return self._rec is not None and self._rec.poll() is None

    def play_stream_running(self) -> bool:
        return (
            self._play_alive.is_set()
            and self._play_thread is not None
            and self._play_thread.is_alive()
            and self._play is not None
            and self._play.poll() is None
        )

    def pos(self) -> int:
        with self._lock:
            return self._base + len(self._buf)

    def read(self, since: int, until: int | None = None) -> bytes:
        with self._lock:
            end = self._base + len(self._buf) if until is None else until
            a = max(0, since - self._base)
            b = max(a, end - self._base)
            return bytes(self._buf[a:b])

    # ------------------------------------------------------------------ playback
    def play(self, pcm: bytes, wait: bool = True, interrupt=None) -> dict:
        """Play raw 8 kHz s16 mono PCM over the persistent ALSA stream. `interrupt()` -> True stops early."""
        even = len(pcm) - (len(pcm) % 2)
        pcm = pcm[:even]
        if not pcm:
            return {"ok": True, "played_s": 0.0, "audio_s": 0.0, "first_audio_s": 0.0, "interrupted": False}
        self._ensure_play_stream()
        t0 = time.time()
        pcm, _ = _fade_in_pcm(pcm)
        dur = len(pcm) / BYTES_PER_S
        job = _PlayJob(buf=bytearray(pcm), eof=True, total_bytes=len(pcm))
        with self._play_lock:
            old = self._job
            if old is not None:
                old.cancelled = True
                old.buf.clear()
                old.done.set()
            self._job = job
            self.playing.set()
        if not wait:
            return {"ok": True, "async": True}
        cut = False
        while not job.done.wait(timeout=0.02):
            if interrupt is not None and interrupt():
                cut = True
                self.stop_play()
                break
            if time.time() - t0 > dur + 5:
                self.stop_play()
                break
        first_audio_s = round(max(0.0, job.first_ts - t0), 3) if job.first_ts is not None else 0.0
        played_s = round(job.played_bytes / BYTES_PER_S, 2)
        return {
            "ok": True,
            "played_s": played_s,
            "audio_s": round(dur, 2),
            "first_audio_s": first_audio_s,
            "interrupted": cut,
        }

    def play_stream(self, chunks, interrupt=None) -> dict:
        """Like play(), but PCM arrives as an iterable (streaming TTS): sound starts with the first chunk.

        Double-step barge-in on interrupt():
          1. Upstream cancel: signal feed thread to stop and close `chunks` generator (stops TTS HTTP stream/billing).
          2. Downstream flush: `flush()` discards queued unplayed audio immediately while keeping `aplay` alive.
        """
        self._ensure_play_stream()
        t0 = time.time()
        job = _PlayJob(eof=False)
        with self._play_lock:
            old = self._job
            if old is not None:
                old.cancelled = True
                old.buf.clear()
                old.done.set()
            self._job = job
            self.playing.set()

        st: dict[str, Any] = {"bytes": 0, "done": False, "err": None, "upstream_closed": False, "last_chunk_ts": t0}
        stop_feed = threading.Event()

        def _close_chunks():
            if st["upstream_closed"]:
                return
            st["upstream_closed"] = True
            close_fn = getattr(chunks, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

        def feed():
            carry = b""
            fade_idx = 0
            try:
                for c in chunks:
                    if stop_feed.is_set() or job.cancelled or not self._play_alive.is_set():
                        break
                    c = carry + c
                    cut = len(c) - len(c) % 2
                    c, carry = c[:cut], c[cut:]
                    if c:
                        c, fade_idx = _fade_in_pcm(c, fade_idx)
                        with self._play_lock:
                            if job.cancelled:
                                break
                            job.buf += c
                            job.total_bytes += len(c)
                        st["bytes"] += len(c)
                        st["last_chunk_ts"] = time.time()
            except Exception as e:
                if not stop_feed.is_set():
                    st["err"] = str(e)
                    log.warning("tts stream failed: %s", e)
            finally:
                _close_chunks()
                with self._play_lock:
                    job.eof = True
                st["done"] = True

        feed_th = threading.Thread(target=feed, name="uac-feed", daemon=True)
        feed_th.start()
        cut = False
        while not job.done.wait(timeout=0.02):
            if interrupt is not None and interrupt():
                cut = True
                stop_feed.set()
                _close_chunks()
                self.flush()
                break
            if st["done"] and time.time() - (job.first_ts or t0) > (st["bytes"] / BYTES_PER_S) + 8:
                self.flush()
                break
            if not st["done"] and time.time() - st["last_chunk_ts"] > 45:
                stop_feed.set()
                _close_chunks()
                self.flush()
                break
        feed_th.join(timeout=1.0)
        first_audio_s = round(max(0.0, job.first_ts - t0), 3) if job.first_ts is not None else None
        played_s = round(job.played_bytes / BYTES_PER_S, 2)
        return {
            "ok": st["err"] is None or st["bytes"] > 0,
            "played_s": played_s,
            "total_s": round(time.time() - t0, 2),
            "audio_s": round(st["bytes"] / BYTES_PER_S, 2),
            "first_audio_s": first_audio_s,
            "interrupted": cut,
            "stream_error": st["err"],
        }

    def flush(self) -> None:
        """Discard queued-but-unplayed playback audio immediately (Step 2 of double-step barge-in)."""
        self.stop_play()

    def stop_play(self) -> None:
        """Stop current utterance immediately while keeping the persistent aplay stream open."""
        had_job = False
        with self._play_lock:
            job, self._job = self._job, None
            self.playing.clear()
            if job is not None:
                had_job = True
                job.cancelled = True
                job.buf.clear()
                job.done.set()
        if had_job:
            self.notify_playback_clear()

    def stop(self) -> None:
        self.pause_play_stream()
        r, self._rec = self._rec, None
        if r and r.poll() is None:
            r.kill()
            try:
                r.wait(timeout=2)
            except Exception:
                pass
            log.info("capture + persistent playback stopped")
