"""Per-call automatic dual-track (stereo) recording for modem-daemon (Scheme A: in-process UAC PCM tap).

Channel layout (8 kHz, 16-bit signed LE, stereo):
  - Left  (L): UAC Capture  (far-end downlink voice, master clock)
  - Right (R): UAC Playback (local AI/TTS uplink voice, aligned to capture clock, zero-padded on silence)

Crash safety:
  - Streams stereo PCM into recordings/YYYY/MM/<call_id>.wav.tmp with periodic RIFF/data header patching.
  - On call end (including abnormal hangup/exception), safely finalizes WAV in `finally`, then asynchronously
    transcodes to stereo Opus (.opus, 24-32 kbps) via ffmpeg and writes sibling <call_id>.json metadata.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import logging
import os
import re
import struct
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np

log = logging.getLogger("recorder")

RATE = 8000
CHANNELS = 2
SAMPLE_WIDTH = 2
BYTES_PER_SAMPLE_MONO = SAMPLE_WIDTH
BYTES_PER_FRAME_STEREO = CHANNELS * SAMPLE_WIDTH     # 4 bytes per stereo frame
BYTES_PER_SEC_MONO = RATE * BYTES_PER_SAMPLE_MONO    # 16000 bytes/s
BYTES_PER_SEC_STEREO = RATE * BYTES_PER_FRAME_STEREO # 32000 bytes/s

MAX_TX_BUF_BYTES = 120 * BYTES_PER_SEC_MONO          # 120s safety cap for queued playback PCM
FLUSH_INTERVAL_BYTES = BYTES_PER_SEC_STEREO          # patch WAV header & flush every ~1s
CALL_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
YYYY_RE = re.compile(r"^\d{4}$")
MM_RE = re.compile(r"^\d{2}$")


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)).strip())
    except (ValueError, AttributeError):
        return default


def _normalize_bitrate(raw: str) -> str:
    """Keep Opus bitrate within 24k-32k (default 32k)."""
    s = (raw or "").strip().lower()
    m = re.fullmatch(r"(\d+)k?", s)
    if not m:
        return "32k"
    kbps = max(24, min(32, int(m.group(1))))
    return f"{kbps}k"


def _iso_ts(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def _digits(s: str | None) -> str:
    return "".join(ch for ch in (s or "") if ch.isdigit())


def _wav_header(data_bytes: int, rate: int = RATE, channels: int = CHANNELS, sample_width: int = SAMPLE_WIDTH) -> bytes:
    byte_rate = rate * channels * sample_width
    block_align = channels * sample_width
    bits = sample_width * 8
    riff_size = 36 + data_bytes
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        riff_size,
        b"WAVE",
        b"fmt ",
        16,
        1,              # PCM
        channels,
        rate,
        byte_rate,
        block_align,
        bits,
        b"data",
        data_bytes,
    )


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            blk = f.read(65536)
            if not blk:
                break
            h.update(blk)
    return h.hexdigest()


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


class CallRecordingSession:
    """Active dual-track streaming WAV recorder for a single call."""

    def __init__(
        self,
        *,
        call_id: str,
        rel_dir: str,
        base_dir: Path,
        number: str | None,
        direction: str | None,
        owner_client_id: str | None,
        started_at: float | None,
        answered_at: float | None,
        bitrate: str,
    ):
        self.call_id = call_id
        self.rel_dir = rel_dir
        self.base_dir = base_dir
        self.dir_path = base_dir / rel_dir
        self.dir_path.mkdir(parents=True, exist_ok=True)

        self.rel_opus = f"{rel_dir}/{call_id}.opus"
        self.rel_json = f"{rel_dir}/{call_id}.json"
        self.opus_path = self.dir_path / f"{call_id}.opus"
        self.json_path = self.dir_path / f"{call_id}.json"
        self.tmp_wav_path = self.dir_path / f"{call_id}.wav.tmp"
        self.recording_url = f"/recordings/{self.rel_opus}"
        self.meta_url = f"/recordings/{self.rel_json}"

        self.number = number
        self.direction = direction
        self.owner_client_id = owner_client_id
        self.started_at = started_at or time.time()
        self.answered_at = answered_at or time.time()
        self.ended_at: float | None = None
        self.end_reason: str | None = None
        self.bitrate = bitrate
        self.status = "recording"

        self._lock = threading.Lock()
        self._closed = False
        self._rx_carry = b""
        self._tx_carry = b""
        self._tx_buf = bytearray()
        self._data_bytes = 0
        self._bytes_since_flush = 0
        self._fh = self.tmp_wav_path.open("w+b")
        self._fh.write(_wav_header(0))
        self._fh.flush()

    def info_summary(self) -> dict[str, Any]:
        return {
            "recording_id": self.call_id,
            "recording_path": str(self.opus_path),
            "recording_url": self.recording_url,
            "meta_url": self.meta_url,
            "status": self.status,
        }

    def on_playback(self, pcm: bytes) -> None:
        """Queue uplink 8 kHz s16le mono PCM to be mixed into the right channel on capture clock."""
        if not pcm:
            return
        with self._lock:
            if self._closed:
                return
            data = self._tx_carry + pcm
            even = len(data) - (len(data) % 2)
            self._tx_carry = data[even:]
            if even <= 0:
                return
            self._tx_buf += data[:even]
            overflow = len(self._tx_buf) - MAX_TX_BUF_BYTES
            if overflow > 0:
                overflow += overflow % 2
                del self._tx_buf[:overflow]

    def on_playback_clear(self) -> None:
        """Drop queued unplayed uplink PCM (called on barge-in / stop_play / flush)."""
        with self._lock:
            self._tx_buf.clear()
            self._tx_carry = b""

    def on_capture(self, pcm: bytes) -> None:
        """Receive downlink 8 kHz s16le mono PCM (master clock), mix with playback R, stream to WAV."""
        if not pcm:
            return
        with self._lock:
            if self._closed:
                return
            data = self._rx_carry + pcm
            even = len(data) - (len(data) % 2)
            self._rx_carry = data[even:]
            if even <= 0:
                return
            left_bytes = data[:even]
            n_samples = even // 2

            avail = len(self._tx_buf)
            if avail >= even:
                right_bytes = bytes(self._tx_buf[:even])
                del self._tx_buf[:even]
            elif avail > 0:
                take = avail - (avail % 2)
                right_bytes = bytes(self._tx_buf[:take]) + (b"\x00" * (even - take))
                del self._tx_buf[:take]
            else:
                right_bytes = b"\x00" * even

            left_arr = np.frombuffer(left_bytes, dtype=np.int16)
            right_arr = np.frombuffer(right_bytes, dtype=np.int16)
            stereo = np.empty(n_samples * 2, dtype=np.int16)
            stereo[0::2] = left_arr
            stereo[1::2] = right_arr
            raw_stereo = stereo.tobytes()

            try:
                self._fh.write(raw_stereo)
                self._data_bytes += len(raw_stereo)
                self._bytes_since_flush += len(raw_stereo)
                if self._bytes_since_flush >= FLUSH_INTERVAL_BYTES:
                    self._patch_header_locked()
                    self._bytes_since_flush = 0
            except Exception as e:
                log.warning("recording %s write failed: %s", self.call_id, e)

    def _patch_header_locked(self) -> None:
        if self._fh is None or self._fh.closed:
            return
        self._fh.seek(0)
        self._fh.write(_wav_header(self._data_bytes))
        self._fh.seek(0, os.SEEK_END)
        self._fh.flush()

    def close(self) -> int:
        """Safely finalize and close the streaming WAV file. Idempotent."""
        with self._lock:
            if self._closed:
                return self._data_bytes
            self._closed = True
            self._tx_buf.clear()
            self._tx_carry = b""
            self._rx_carry = b""
            try:
                if self._fh is not None and not self._fh.closed:
                    if self._data_bytes == 0:
                        # Write 20ms of stereo silence so ffmpeg always produces a valid .opus file
                        silence = b"\x00" * (160 * BYTES_PER_FRAME_STEREO)
                        self._fh.write(silence)
                        self._data_bytes = len(silence)
                    self._patch_header_locked()
                    try:
                        os.fsync(self._fh.fileno())
                    except OSError:
                        pass
                    self._fh.close()
            except Exception as e:
                log.warning("recording %s close failed: %s", self.call_id, e)
                try:
                    if self._fh is not None and not self._fh.closed:
                        self._fh.close()
                except Exception:
                    pass
            return self._data_bytes

    @property
    def audio_duration_s(self) -> float:
        return round(self._data_bytes / BYTES_PER_SEC_STEREO, 2)


class RecordingManager:
    """Manages per-call stereo recording lifecycle, async Opus transcoding, metadata JSON, listing, and retention."""

    def __init__(self, data_dir: str | Path):
        self.data_dir = Path(data_dir)
        self.rec_root = self.data_dir / "recordings"
        self.rec_root.mkdir(parents=True, exist_ok=True)

        self.enabled = _env_bool("RECORDING_ENABLED", True)
        self.retention_days = _env_int("RECORDING_RETENTION_DAYS", 90)
        self.bitrate = _normalize_bitrate(os.environ.get("RECORDING_OPUS_BITRATE", "32k"))

        self._lock = threading.Lock()
        self._active: CallRecordingSession | None = None
        self._pending: dict[str, dict[str, Any]] = {}          # call_id -> live/transcoding meta
        self._transcripts: dict[str, list[dict[str, Any]]] = {}
        self._transcript_is_converse: set[str] = set()
        self._meta_paths: dict[str, Path] = {}
        self._transcode_threads: dict[str, threading.Thread] = {}
        self._last_cleanup = 0.0

    # ------------------------------------------------------------------ startup & maintenance
    def start(self) -> None:
        threading.Thread(target=self._startup_maintenance, name="rec-maint", daemon=True).start()

    def _startup_maintenance(self) -> None:
        try:
            self._recover_orphaned_wavs()
        except Exception as e:
            log.warning("recording orphan recovery failed: %s", e)
        while True:
            try:
                self.cleanup_expired()
            except Exception as e:
                log.warning("recording retention cleanup failed: %s", e)
            time.sleep(6 * 3600)

    def _recover_orphaned_wavs(self) -> None:
        """Convert any leftover .wav.tmp from a hard crash into .opus + .json."""
        now = time.time()
        for year_dir in self._iter_month_dirs():
            for wav_tmp in year_dir.glob("*.wav.tmp"):
                cid = wav_tmp.name[:-len(".wav.tmp")]
                if not CALL_ID_RE.fullmatch(cid):
                    continue
                with self._lock:
                    if self._active and self._active.call_id == cid:
                        continue
                try:
                    st = wav_tmp.stat()
                except FileNotFoundError:
                    continue
                if now - st.st_mtime < 5.0:
                    continue
                opus_path = wav_tmp.with_name(f"{cid}.opus")
                json_path = wav_tmp.with_name(f"{cid}.json")
                if opus_path.exists() and json_path.exists():
                    continue
                rel_dir = f"{year_dir.parent.name}/{year_dir.name}"
                log.info("recovering orphaned call recording %s", wav_tmp)
                self._transcode_wav_file(
                    call_id=cid,
                    rel_dir=rel_dir,
                    wav_path=wav_tmp,
                    opus_path=opus_path,
                    json_path=json_path,
                    meta_seed={
                        "call_id": cid,
                        "recording_id": cid,
                        "number": None,
                        "direction": None,
                        "owner_client_id": None,
                        "started_at": st.st_mtime,
                        "answered_at": st.st_mtime,
                        "ended_at": st.st_mtime,
                        "end_reason": "recovered_after_crash",
                    },
                )

    def _iter_month_dirs(self) -> list[Path]:
        dirs: list[Path] = []
        if not self.rec_root.exists():
            return dirs
        for y in sorted(self.rec_root.iterdir(), reverse=True):
            if not (y.is_dir() and YYYY_RE.fullmatch(y.name)):
                continue
            for m in sorted(y.iterdir(), reverse=True):
                if m.is_dir() and MM_RE.fullmatch(m.name):
                    dirs.append(m)
        return dirs

    def cleanup_expired(self) -> int:
        """Delete call recordings older than retention_days under recordings/YYYY/MM/."""
        if self.retention_days <= 0:
            return 0
        cutoff = time.time() - self.retention_days * 86400
        removed = 0
        for mdir in self._iter_month_dirs():
            for f in list(mdir.iterdir()):
                if not f.is_file():
                    continue
                if not (f.name.endswith(".opus") or f.name.endswith(".json") or f.name.endswith(".wav") or f.name.endswith(".wav.tmp")):
                    continue
                try:
                    if f.stat().st_mtime < cutoff:
                        f.unlink(missing_ok=True)
                        removed += 1
                except Exception as e:
                    log.warning("cleanup failed for %s: %s", f, e)
            try:
                if not any(mdir.iterdir()):
                    mdir.rmdir()
                if not any(mdir.parent.iterdir()):
                    mdir.parent.rmdir()
            except OSError:
                pass
        self._last_cleanup = time.time()
        if removed:
            log.info("recording retention cleanup removed %d expired file(s) (>%dd)", removed, self.retention_days)
        return removed

    # ------------------------------------------------------------------ call lifecycle
    def start_call(
        self,
        *,
        call_id: str,
        number: str | None = None,
        direction: str | None = None,
        owner_client_id: str | None = None,
        started_at: float | None = None,
        answered_at: float | None = None,
    ) -> CallRecordingSession | None:
        if not self.enabled or not call_id:
            return None
        with self._lock:
            if self._active is not None:
                if self._active.call_id == call_id:
                    if number:
                        self._active.number = number
                    return self._active
                # Safety: close stale session if previous call didn't clean up
                stale = self._active
                self._active = None
                threading.Thread(target=self._finalize_session, args=(stale, {}), daemon=True).start()

            ref_ts = answered_at or started_at or time.time()
            dt = datetime.datetime.fromtimestamp(ref_ts).astimezone()
            rel_dir = f"{dt.strftime('%Y')}/{dt.strftime('%m')}"
            session = CallRecordingSession(
                call_id=call_id,
                rel_dir=rel_dir,
                base_dir=self.rec_root,
                number=number,
                direction=direction,
                owner_client_id=owner_client_id,
                started_at=started_at or ref_ts,
                answered_at=answered_at or ref_ts,
                bitrate=self.bitrate,
            )
            self._active = session
            self._meta_paths[call_id] = session.json_path
            self._pending[call_id] = self._build_meta(session, status="recording")
            log.info("call recording started: call_id=%s path=%s", call_id, session.rel_opus)
            return session

    def active_session(self) -> CallRecordingSession | None:
        with self._lock:
            return self._active

    def get_call_info(self, call_id: str | None) -> dict[str, Any]:
        if not call_id:
            return {"recording_id": None, "recording_path": None, "recording_url": None}
        with self._lock:
            if self._active and self._active.call_id == call_id:
                return self._active.info_summary()
            if call_id in self._pending:
                m = self._pending[call_id]
                return {
                    "recording_id": m.get("recording_id"),
                    "recording_path": m.get("recording_path"),
                    "recording_url": m.get("recording_url"),
                    "meta_url": m.get("meta_url"),
                    "status": m.get("status"),
                }
        found = self._find_json_path(call_id)
        if found:
            rel_dir = f"{found.parent.parent.name}/{found.parent.name}"
            opus = found.with_suffix(".opus")
            return {
                "recording_id": call_id,
                "recording_path": str(opus),
                "recording_url": f"/recordings/{rel_dir}/{call_id}.opus",
                "meta_url": f"/recordings/{rel_dir}/{call_id}.json",
                "status": "ready" if opus.exists() else "unknown",
            }
        return {"recording_id": None, "recording_path": None, "recording_url": None}

    def finish_call(
        self,
        call_id: str | None = None,
        *,
        number: str | None = None,
        direction: str | None = None,
        owner_client_id: str | None = None,
        started_at: float | None = None,
        answered_at: float | None = None,
        ended_at: float | None = None,
        end_reason: str | None = None,
    ) -> dict[str, Any] | None:
        """Close the active recording WAV immediately (safe in finally) and launch async Opus transcoding."""
        with self._lock:
            session = self._active
            if session is None:
                return None
            if call_id and session.call_id != call_id:
                return None
            self._active = None
            session.status = "transcoding"
            if number:
                session.number = number
            if direction:
                session.direction = direction
            if owner_client_id:
                session.owner_client_id = owner_client_id
            if started_at is not None:
                session.started_at = started_at
            if answered_at is not None:
                session.answered_at = answered_at
            session.ended_at = ended_at or time.time()
            session.end_reason = end_reason or "hangup"

        # Close WAV synchronously so file is safely flushed & sealed before returning
        try:
            session.close()
        except Exception as e:
            log.warning("closing recording %s failed: %s", session.call_id, e)

        with self._lock:
            self._pending[session.call_id] = self._build_meta(session, status="transcoding")

        th = threading.Thread(
            target=self._finalize_session,
            args=(session, {}),
            name=f"rec-opus-{session.call_id}",
            daemon=True,
        )
        with self._lock:
            self._transcode_threads[session.call_id] = th
        th.start()
        return session.info_summary()

    def wait_transcode(self, call_id: str, timeout: float = 15.0) -> bool:
        """Wait for async Opus transcode of call_id to finish (useful in tests)."""
        with self._lock:
            th = self._transcode_threads.get(call_id)
        if th is None:
            return True
        th.join(timeout=timeout)
        return not th.is_alive()

    # ------------------------------------------------------------------ transcript sync
    def set_transcript(self, call_id: str | None, transcript: list[dict[str, Any]]) -> None:
        if not call_id:
            return
        snap = list(transcript)
        json_path: Path | None = None
        with self._lock:
            self._transcripts[call_id] = snap
            self._transcript_is_converse.add(call_id)
            self._prune_caches_locked()
            if call_id in self._pending:
                self._pending[call_id]["transcript"] = snap
            json_path = self._meta_paths.get(call_id)
        if json_path is None:
            json_path = self._find_json_path(call_id)
        if json_path and json_path.exists():
            self._patch_json_transcript(json_path, snap)

    def append_transcript(self, call_id: str | None, who: str, text: str) -> None:
        """Record standalone say()/listen() utterances when not inside converse()."""
        if not call_id or not (text or "").strip():
            return
        with self._lock:
            if call_id in self._transcript_is_converse:
                return
            arr = self._transcripts.setdefault(call_id, [])
            arr.append({"who": who, "text": text.strip(), "ts": round(time.time(), 3)})
            self._prune_caches_locked()
            snap = list(arr)
            if call_id in self._pending:
                self._pending[call_id]["transcript"] = snap
            json_path = self._meta_paths.get(call_id)
        if json_path and json_path.exists():
            self._patch_json_transcript(json_path, snap)

    def _patch_json_transcript(self, json_path: Path, transcript: list[dict[str, Any]]) -> None:
        try:
            with self._lock:
                if not json_path.exists():
                    return
                data = json.loads(json_path.read_text(encoding="utf-8"))
                data["transcript"] = transcript
                _atomic_write_json(json_path, data)
        except Exception as e:
            log.warning("updating transcript in %s failed: %s", json_path, e)

    def _prune_caches_locked(self) -> None:
        if len(self._transcripts) > 100:
            for k in list(self._transcripts.keys())[:-50]:
                if not (self._active and self._active.call_id == k):
                    self._transcripts.pop(k, None)
                    self._transcript_is_converse.discard(k)
        if len(self._meta_paths) > 200:
            for k in list(self._meta_paths.keys())[:-100]:
                if not (self._active and self._active.call_id == k):
                    self._meta_paths.pop(k, None)

    # ------------------------------------------------------------------ transcoding & JSON
    def _build_meta(
        self,
        session: CallRecordingSession,
        *,
        status: str,
        size_bytes: int | None = None,
        sha256: str | None = None,
        error: str | None = None,
        fallback_wav: str | None = None,
    ) -> dict[str, Any]:
        dur = 0.0
        if session.ended_at and session.answered_at:
            dur = round(max(0.0, session.ended_at - session.answered_at), 2)
        elif session.ended_at and session.started_at:
            dur = round(max(0.0, session.ended_at - session.started_at), 2)
        else:
            dur = session.audio_duration_s
        meta: dict[str, Any] = {
            "call_id": session.call_id,
            "recording_id": session.call_id,
            "number": session.number,
            "direction": session.direction,
            "owner_client_id": session.owner_client_id,
            "started_at": session.started_at,
            "answered_at": session.answered_at,
            "ended_at": session.ended_at,
            "started_at_iso": _iso_ts(session.started_at),
            "answered_at_iso": _iso_ts(session.answered_at),
            "ended_at_iso": _iso_ts(session.ended_at),
            "duration_s": dur,
            "audio_duration_s": session.audio_duration_s,
            "end_reason": session.end_reason,
            "format": "opus",
            "channels": CHANNELS,
            "channel_layout": {"left": "far_end_capture", "right": "local_playback"},
            "sample_rate": RATE,
            "bitrate": session.bitrate,
            "file": session.rel_opus,
            "recording_path": str(session.opus_path),
            "recording_url": session.recording_url,
            "meta_path": str(session.json_path),
            "meta_url": session.meta_url,
            "size_bytes": size_bytes,
            "sha256": sha256,
            "status": status,
            "transcript": list(self._transcripts.get(session.call_id, [])),
        }
        if error:
            meta["error"] = error
        if fallback_wav:
            meta["fallback_wav"] = fallback_wav
        return meta

    def _finalize_session(self, session: CallRecordingSession, _extra: dict[str, Any]) -> None:
        try:
            session.close()
            self._transcode_wav_file(
                call_id=session.call_id,
                rel_dir=session.rel_dir,
                wav_path=session.tmp_wav_path,
                opus_path=session.opus_path,
                json_path=session.json_path,
                session=session,
            )
        finally:
            with self._lock:
                self._pending.pop(session.call_id, None)
                self._transcode_threads.pop(session.call_id, None)
            if self.retention_days > 0 and time.time() - self._last_cleanup > 6 * 3600:
                try:
                    self.cleanup_expired()
                except Exception as e:
                    log.warning("post-call retention cleanup failed: %s", e)

    def _transcode_wav_file(
        self,
        *,
        call_id: str,
        rel_dir: str,
        wav_path: Path,
        opus_path: Path,
        json_path: Path,
        session: CallRecordingSession | None = None,
        meta_seed: dict[str, Any] | None = None,
    ) -> None:
        t0 = time.time()
        tmp_opus = opus_path.with_name(opus_path.name + ".tmp")
        bitrate = session.bitrate if session else self.bitrate
        cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(wav_path),
            "-ac", str(CHANNELS),
            "-c:a", "libopus",
            "-b:a", bitrate,
            "-vbr", "on",
            "-application", "voip",
            "-f", "opus",
            str(tmp_opus),
        ]
        try:
            subprocess.run(cmd, check=True, capture_output=True, timeout=120)
            os.replace(tmp_opus, opus_path)
            size_bytes = opus_path.stat().st_size
            digest = _sha256_file(opus_path)
            with self._lock:
                if session is not None:
                    session.status = "ready"
                    meta = self._build_meta(session, status="ready", size_bytes=size_bytes, sha256=digest)
                else:
                    seed = meta_seed or {}
                    meta = {
                        "call_id": call_id,
                        "recording_id": call_id,
                        "number": seed.get("number"),
                        "direction": seed.get("direction"),
                        "owner_client_id": seed.get("owner_client_id"),
                        "started_at": seed.get("started_at"),
                        "answered_at": seed.get("answered_at"),
                        "ended_at": seed.get("ended_at"),
                        "started_at_iso": _iso_ts(seed.get("started_at")),
                        "answered_at_iso": _iso_ts(seed.get("answered_at")),
                        "ended_at_iso": _iso_ts(seed.get("ended_at")),
                        "duration_s": round(max(0.0, (seed.get("ended_at") or 0) - (seed.get("answered_at") or 0)), 2),
                        "end_reason": seed.get("end_reason"),
                        "format": "opus",
                        "channels": CHANNELS,
                        "channel_layout": {"left": "far_end_capture", "right": "local_playback"},
                        "sample_rate": RATE,
                        "bitrate": bitrate,
                        "file": f"{rel_dir}/{call_id}.opus",
                        "recording_path": str(opus_path),
                        "recording_url": f"/recordings/{rel_dir}/{call_id}.opus",
                        "meta_path": str(json_path),
                        "meta_url": f"/recordings/{rel_dir}/{call_id}.json",
                        "size_bytes": size_bytes,
                        "sha256": digest,
                        "status": "ready",
                        "transcript": list(self._transcripts.get(call_id, [])),
                    }
                _atomic_write_json(json_path, meta)
            try:
                wav_path.unlink(missing_ok=True)
            except OSError:
                pass
            log.info(
                "call recording ready: call_id=%s size=%dB sha256=%s elapsed=%.2fs",
                call_id, size_bytes, digest[:12], time.time() - t0,
            )
        except Exception as e:
            err_msg = str(e)
            if isinstance(e, subprocess.CalledProcessError) and e.stderr:
                err_msg = e.stderr.decode(errors="replace").strip()[:300]
            log.error("call recording transcode failed for %s: %s", call_id, err_msg)
            try:
                tmp_opus.unlink(missing_ok=True)
            except OSError:
                pass
            fallback = wav_path.with_name(f"{call_id}.wav")
            try:
                if wav_path.exists():
                    os.replace(wav_path, fallback)
            except OSError:
                fallback = wav_path
            with self._lock:
                if session is not None:
                    session.status = "transcode_failed"
                    meta = self._build_meta(
                        session,
                        status="transcode_failed",
                        error=err_msg,
                        fallback_wav=str(fallback),
                    )
                    _atomic_write_json(json_path, meta)

    # ------------------------------------------------------------------ query API (MCP / HTTP)
    def _find_json_path(self, call_id: str) -> Path | None:
        if not CALL_ID_RE.fullmatch(call_id or ""):
            return None
        with self._lock:
            cached = self._meta_paths.get(call_id)
        if cached and cached.exists():
            return cached
        for mdir in self._iter_month_dirs():
            cand = mdir / f"{call_id}.json"
            if cand.exists():
                with self._lock:
                    self._meta_paths[call_id] = cand
                return cand
        return None

    def list_recordings(self, limit: int = 20, number: str = "") -> dict[str, Any]:
        lim = max(1, min(int(limit or 20), 200))
        num_q = (number or "").strip()
        num_digits = _digits(num_q)

        seen_ids: set[str] = set()
        records: list[dict[str, Any]] = []

        # Include currently active / transcoding recordings first
        with self._lock:
            live_items = list(self._pending.values())
        for m in live_items:
            cid = m.get("call_id")
            if not cid or cid in seen_ids:
                continue
            if not self._number_matches(m.get("number"), num_q, num_digits):
                continue
            seen_ids.add(cid)
            records.append(self._list_entry(m))

        # Scan persisted recordings/YYYY/MM/*.json newest first
        json_files: list[tuple[float, Path]] = []
        for mdir in self._iter_month_dirs():
            for jf in mdir.glob("*.json"):
                try:
                    json_files.append((jf.stat().st_mtime, jf))
                except OSError:
                    continue
        json_files.sort(key=lambda x: x[0], reverse=True)

        for _, jf in json_files:
            if len(records) >= lim:
                break
            try:
                m = json.loads(jf.read_text(encoding="utf-8"))
            except Exception:
                continue
            cid = m.get("call_id") or jf.stem
            if cid in seen_ids:
                continue
            if not self._number_matches(m.get("number"), num_q, num_digits):
                continue
            seen_ids.add(cid)
            records.append(self._list_entry(m))

        records.sort(key=lambda r: float(r.get("started_at") or 0.0), reverse=True)
        records = records[:lim]
        return {
            "ok": True,
            "enabled": self.enabled,
            "retention_days": self.retention_days,
            "count": len(records),
            "items": records,
        }

    def get_recording(self, call_id: str) -> dict[str, Any]:
        cid = (call_id or "").strip()
        if not CALL_ID_RE.fullmatch(cid):
            return {"ok": False, "status": 400, "error_code": "INVALID_CALL_ID",
                    "error": f"invalid call_id: {call_id!r}"}

        # Prefer disk JSON if ready; otherwise return live/transcoding snapshot
        jf = self._find_json_path(cid)
        if jf and jf.exists():
            try:
                meta = json.loads(jf.read_text(encoding="utf-8"))
                opus_p = Path(meta.get("recording_path") or jf.with_suffix(".opus"))
                meta["exists"] = opus_p.exists()
                return {"ok": True, **meta}
            except Exception as e:
                return {"ok": False, "status": 500, "error_code": "READ_ERROR", "error": str(e)}

        with self._lock:
            live = self._pending.get(cid)
            if live is not None:
                return {"ok": True, "exists": False, **dict(live)}

        return {"ok": False, "status": 404, "error_code": "NOT_FOUND",
                "error": f"recording for call_id '{cid}' not found"}

    @staticmethod
    def _number_matches(stored: str | None, query: str, query_digits: str) -> bool:
        if not query:
            return True
        s = stored or ""
        if query in s:
            return True
        if query_digits and query_digits in _digits(s):
            return True
        return False

    @staticmethod
    def _list_entry(m: dict[str, Any]) -> dict[str, Any]:
        tr = m.get("transcript") or []
        return {
            "call_id": m.get("call_id"),
            "recording_id": m.get("recording_id") or m.get("call_id"),
            "number": m.get("number"),
            "direction": m.get("direction"),
            "owner_client_id": m.get("owner_client_id"),
            "started_at": m.get("started_at"),
            "started_at_iso": m.get("started_at_iso"),
            "ended_at": m.get("ended_at"),
            "ended_at_iso": m.get("ended_at_iso"),
            "duration_s": m.get("duration_s"),
            "end_reason": m.get("end_reason"),
            "status": m.get("status"),
            "size_bytes": m.get("size_bytes"),
            "sha256": m.get("sha256"),
            "recording_path": m.get("recording_path"),
            "recording_url": m.get("recording_url"),
            "meta_url": m.get("meta_url"),
            "transcript_turns": len(tr) if isinstance(tr, list) else 0,
        }
