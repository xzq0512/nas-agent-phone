"""Persistent 8 kHz s16le mono PCM cache & async preloader for low-latency call TTS.

Cache key: (text, voice_id, model, engine) -> /data/tts_cache/<sha256[:32]>.pcm
Lookup order:
  1. In-memory LRU (0 ms)
  2. Local raw PCM disk cache (/data/tts_cache/, ~0.2 ms, zero ffmpeg)
  3. In-flight async preload (waits only for remaining synthesis time; avoids duplicate API calls)
  4. Cache miss -> synthesize + transcode to 8 kHz s16le mono PCM, persist atomically
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

log = logging.getLogger("tts_cache")

PCM_RATE = 8000
PCM_BYTES_PER_S = PCM_RATE * 2


@dataclass
class _InflightJob:
    done: threading.Event = field(default_factory=threading.Event)
    pcm: bytes | None = None
    error: Exception | None = None
    started_at: float = field(default_factory=time.time)


class TtsPcmCache:
    def __init__(
        self,
        cache_dir: str | Path,
        synth_fn: Callable[[str], bytes],
        identity_fn: Callable[[], tuple[str, str, str]],
        mem_max_items: int = 64,
        disk_max_files: int = 500,
        disk_max_text_len: int = 300,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._synth_fn = synth_fn
        self._identity_fn = identity_fn
        self._mem_max = max(8, int(mem_max_items))
        self._disk_max = max(32, int(disk_max_files))
        self._disk_max_text_len = max(32, int(disk_max_text_len))

        self._lock = threading.Lock()
        self._mem: OrderedDict[str, bytes] = OrderedDict()
        self._inflight: dict[str, _InflightJob] = {}
        self._stats = {
            "hits_mem": 0,
            "hits_disk": 0,
            "hits_inflight": 0,
            "misses": 0,
            "preloads_started": 0,
            "preload_errors": 0,
        }

    def cache_key(self, text: str) -> tuple[str, str, tuple[str, str, str]]:
        norm = (text or "").strip()
        engine, model, voice_id = self._identity_fn()
        payload = json.dumps([norm, voice_id, model, engine], ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        key = hashlib.sha256(payload).hexdigest()[:32]
        return key, norm, (engine, model, voice_id)

    def _disk_path(self, key: str) -> Path:
        return self.cache_dir / f"{key}.pcm"

    def _mem_put_locked(self, key: str, pcm: bytes) -> None:
        self._mem[key] = pcm
        self._mem.move_to_end(key)
        while len(self._mem) > self._mem_max:
            self._mem.popitem(last=False)

    def _read_disk(self, key: str) -> bytes | None:
        p = self._disk_path(key)
        if not p.is_file():
            return None
        try:
            data = p.read_bytes()
            even = len(data) - (len(data) % 2)
            if even <= 0:
                return None
            return data[:even]
        except Exception as e:
            log.warning("tts_cache read failed for %s: %s", p.name, e)
            return None

    def _write_disk(self, key: str, pcm: bytes) -> None:
        if not pcm:
            return
        p = self._disk_path(key)
        tmp = self.cache_dir / f".{key}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            tmp.write_bytes(pcm)
            os.replace(tmp, p)
        except Exception as e:
            log.warning("tts_cache write failed for %s: %s", p.name, e)
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass
            return
        self._maybe_evict_disk()

    def _maybe_evict_disk(self) -> None:
        try:
            files = list(self.cache_dir.glob("*.pcm"))
            if len(files) <= self._disk_max:
                return
            files.sort(key=lambda f: f.stat().st_mtime)
            for old in files[: len(files) - self._disk_max]:
                try:
                    old.unlink(missing_ok=True)
                except Exception:
                    pass
        except Exception:
            pass

    def put(self, text: str, pcm: bytes) -> str:
        """Store raw 8 kHz s16le mono PCM in memory LRU and disk cache."""
        key, norm, _ = self.cache_key(text)
        if not norm or not pcm:
            return key
        even = len(pcm) - (len(pcm) % 2)
        if even <= 0:
            return key
        pcm = pcm[:even]
        with self._lock:
            self._mem_put_locked(key, pcm)
        if len(norm) <= self._disk_max_text_len:
            self._write_disk(key, pcm)
        return key

    def _start_or_get_inflight(self, key: str, norm: str) -> tuple[_InflightJob, bool]:
        """Return (job, started_new). Caller must invoke `_run_job` if started_new is True."""
        with self._lock:
            existing = self._inflight.get(key)
            if existing is not None:
                return existing, False
            job = _InflightJob()
            self._inflight[key] = job
            return job, True

    def _run_job(self, key: str, norm: str, job: _InflightJob, persist: bool = True) -> None:
        try:
            pcm = self._synth_fn(norm)
            if not pcm:
                raise RuntimeError("TTS synthesis returned empty PCM")
            even = len(pcm) - (len(pcm) % 2)
            pcm = pcm[:even]
            if not pcm:
                raise RuntimeError("TTS synthesis returned empty PCM")
            with self._lock:
                self._mem_put_locked(key, pcm)
            if persist and len(norm) <= self._disk_max_text_len:
                self._write_disk(key, pcm)
            job.pcm = pcm
        except Exception as e:
            job.error = e
            with self._lock:
                self._stats["preload_errors"] += 1
            log.warning("tts_cache synthesis failed (key=%s): %s", key[:8], e)
        finally:
            with self._lock:
                if self._inflight.get(key) is job:
                    self._inflight.pop(key, None)
            job.done.set()

    def preload(self, text: str, wait: bool = False, timeout_s: float = 60.0) -> dict:
        """Warm memory & disk PCM cache for `text` (non-blocking by default)."""
        key, norm, (engine, model, voice_id) = self.cache_key(text)
        if not norm:
            return {"ok": False, "error": "empty text"}
        path = self._disk_path(key)
        with self._lock:
            pcm = self._mem.get(key)
            if pcm is not None:
                self._mem.move_to_end(key)
                return {
                    "ok": True,
                    "cached": True,
                    "source": "memory",
                    "in_flight": False,
                    "pcm_bytes": len(pcm),
                    "audio_s": round(len(pcm) / PCM_BYTES_PER_S, 2),
                    "cache_key": key,
                    "cache_path": str(path),
                    "engine": engine,
                    "model": model,
                    "voice_id": voice_id,
                }
        disk_pcm = self._read_disk(key)
        if disk_pcm is not None:
            with self._lock:
                self._mem_put_locked(key, disk_pcm)
            return {
                "ok": True,
                "cached": True,
                "source": "disk",
                "in_flight": False,
                "pcm_bytes": len(disk_pcm),
                "audio_s": round(len(disk_pcm) / PCM_BYTES_PER_S, 2),
                "cache_key": key,
                "cache_path": str(path),
                "engine": engine,
                "model": model,
                "voice_id": voice_id,
            }

        job, started = self._start_or_get_inflight(key, norm)
        if started:
            with self._lock:
                self._stats["preloads_started"] += 1
            t0 = time.time()
            if wait:
                self._run_job(key, norm, job)
                if job.error is not None:
                    raise job.error
                pcm = job.pcm or b""
                return {
                    "ok": True,
                    "cached": True,
                    "source": "synthesized",
                    "in_flight": False,
                    "pcm_bytes": len(pcm),
                    "audio_s": round(len(pcm) / PCM_BYTES_PER_S, 2),
                    "synth_ms": round((time.time() - t0) * 1000, 1),
                    "cache_key": key,
                    "cache_path": str(path),
                    "engine": engine,
                    "model": model,
                    "voice_id": voice_id,
                }
            threading.Thread(
                target=self._run_job,
                args=(key, norm, job),
                name=f"tts-preload-{key[:8]}",
                daemon=True,
            ).start()
            return {
                "ok": True,
                "cached": False,
                "source": "preload_started",
                "in_flight": True,
                "cache_key": key,
                "cache_path": str(path),
                "engine": engine,
                "model": model,
                "voice_id": voice_id,
            }

        if wait:
            t0 = time.time()
            job.done.wait(timeout=timeout_s)
            if job.error is not None:
                raise job.error
            if job.pcm is not None:
                return {
                    "ok": True,
                    "cached": True,
                    "source": "inflight",
                    "in_flight": False,
                    "pcm_bytes": len(job.pcm),
                    "audio_s": round(len(job.pcm) / PCM_BYTES_PER_S, 2),
                    "wait_ms": round((time.time() - t0) * 1000, 1),
                    "cache_key": key,
                    "cache_path": str(path),
                    "engine": engine,
                    "model": model,
                    "voice_id": voice_id,
                }
            return {"ok": False, "error": "preload timed out", "cache_key": key}

        return {
            "ok": True,
            "cached": False,
            "source": "already_inflight",
            "in_flight": True,
            "cache_key": key,
            "cache_path": str(path),
            "engine": engine,
            "model": model,
            "voice_id": voice_id,
        }

    def get(self, text: str, wait_inflight_s: float = 15.0) -> tuple[bytes | None, str]:
        """Lookup memory -> disk -> in-flight preload. Returns (pcm_or_None, source)."""
        key, norm, _ = self.cache_key(text)
        if not norm:
            return None, "miss"
        with self._lock:
            pcm = self._mem.get(key)
            if pcm is not None:
                self._mem.move_to_end(key)
                self._stats["hits_mem"] += 1
                return pcm, "memory"
            inflight = self._inflight.get(key)
        disk_pcm = self._read_disk(key)
        if disk_pcm is not None:
            with self._lock:
                self._mem_put_locked(key, disk_pcm)
                self._stats["hits_disk"] += 1
            return disk_pcm, "disk"
        if inflight is not None and wait_inflight_s > 0:
            if inflight.done.wait(timeout=wait_inflight_s) and inflight.pcm is not None:
                with self._lock:
                    self._stats["hits_inflight"] += 1
                return inflight.pcm, "inflight"
        return None, "miss"

    def get_or_synthesize(self, text: str, timeout_s: float = 60.0) -> tuple[bytes, str]:
        """Return (pcm, source), synthesizing & caching on miss (with in-flight deduplication)."""
        pcm, src = self.get(text, wait_inflight_s=timeout_s)
        if pcm is not None:
            return pcm, src
        key, norm, _ = self.cache_key(text)
        if not norm:
            raise ValueError("empty text")
        with self._lock:
            self._stats["misses"] += 1
        job, started = self._start_or_get_inflight(key, norm)
        if started:
            self._run_job(key, norm, job)
        else:
            job.done.wait(timeout=timeout_s)
        if job.error is not None:
            raise job.error
        if job.pcm is None:
            raise TimeoutError(f"TTS synthesis timed out for key={key[:8]}")
        return job.pcm, ("synthesized" if started else "inflight")

    def stats(self) -> dict:
        with self._lock:
            st = dict(self._stats)
            st["mem_items"] = len(self._mem)
            st["inflight"] = len(self._inflight)
        try:
            st["disk_items"] = sum(1 for _ in self.cache_dir.glob("*.pcm"))
        except Exception:
            st["disk_items"] = 0
        st["cache_dir"] = str(self.cache_dir)
        return st
