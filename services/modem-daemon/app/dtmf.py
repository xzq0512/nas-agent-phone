"""Dual-channel DTMF detection: EC20 hardware +QTONEDET URC + 8kHz Goertzel fallback."""
from __future__ import annotations

import math
import queue
import re
import struct
import threading
import time
from typing import Callable

ROW_FREQS = (697.0, 770.0, 852.0, 941.0)
COL_FREQS = (1209.0, 1336.0, 1477.0, 1633.0)
KEYPAD = (
    ("1", "2", "3", "A"),
    ("4", "5", "6", "B"),
    ("7", "8", "9", "C"),
    ("*", "0", "#", "D"),
)
VALID_DIGITS = frozenset("0123456789*#ABCD")


def parse_qtonedet_urc(line: str) -> str | None:
    """Parse Quectel +QTONEDET URC into a single DTMF character.

    EC20 emits `+QTONEDET: 49` (ASCII decimal) or occasionally `+QTONEDET: "1"`.
    """
    m = re.match(r'^\+QTONEDET:\s*(.+)$', (line or "").strip())
    if not m:
        return None
    val = m.group(1).strip().strip('"').strip("'")
    if not val:
        return None
    if len(val) == 1 and val.upper() in VALID_DIGITS:
        return val.upper()
    try:
        ch = chr(int(val)).upper()
        if ch in VALID_DIGITS:
            return ch
    except Exception:
        pass
    return None


def _goertzel_power(samples: list[float], freq: float, rate: int = 8000) -> float:
    n = len(samples)
    if n == 0:
        return 0.0
    k = int(0.5 + (n * freq) / rate)
    omega = (2.0 * math.pi * k) / n
    coeff = 2.0 * math.cos(omega)
    s0 = s1 = s2 = 0.0
    for x in samples:
        s0 = x + coeff * s1 - s2
        s2 = s1
        s1 = s0
    return s1 * s1 + s2 * s2 - coeff * s1 * s2


class DTMFDetector:
    """Collects DTMF digits from hardware URC (primary) and UAC PCM Goertzel (secondary)."""

    def __init__(
        self,
        debounce_s: float = 0.12,
        on_digit: Callable[[str, str], None] | None = None,
        sample_rate: int = 8000,
    ):
        self.debounce_s = debounce_s
        self.on_digit = on_digit
        self.sample_rate = sample_rate
        self._lock = threading.Lock()
        self._last_digit: str = ""
        self._last_ts: float = 0.0
        self._q: queue.Queue[str] = queue.Queue()
        self._pcm_buf = bytearray()
        self._soft_candidate: str = ""
        self._soft_streak: int = 0
        self._tap_q: queue.Queue[bytes] | None = None
        self._tap_stop = threading.Event()
        self._tap_thread: threading.Thread | None = None
        self._uac = None

    def _emit(self, digit: str, source: str) -> None:
        now = time.monotonic()
        with self._lock:
            if digit == self._last_digit and (now - self._last_ts) < self.debounce_s:
                return
            self._last_digit = digit
            self._last_ts = now
        self._q.put(digit)
        if self.on_digit:
            try:
                self.on_digit(digit, source)
            except Exception:
                pass

    def feed_urc(self, line: str) -> str | None:
        digit = parse_qtonedet_urc(line)
        if digit:
            self._emit(digit, "urc")
        return digit

    def feed_pcm(self, pcm: bytes) -> str | None:
        if not pcm:
            return None
        self._pcm_buf.extend(pcm)
        win_bytes = 640  # 40ms @ 8kHz s16le
        detected = None
        while len(self._pcm_buf) >= win_bytes:
            chunk = bytes(self._pcm_buf[:win_bytes])
            del self._pcm_buf[:win_bytes]
            d = self._detect_window(chunk)
            if d:
                if d == self._soft_candidate:
                    self._soft_streak += 1
                else:
                    self._soft_candidate = d
                    self._soft_streak = 1
                if self._soft_streak >= 2:
                    self._emit(d, "goertzel")
                    detected = d
                    self._soft_streak = 0
                    self._soft_candidate = ""
            else:
                self._soft_candidate = ""
                self._soft_streak = 0
        return detected

    def _detect_window(self, pcm: bytes) -> str | None:
        n = len(pcm) // 2
        if n < 160:
            return None
        raw = struct.unpack(f"<{n}h", pcm)
        energy = sum(x * x for x in raw) / n
        if energy < 250000.0:
            return None
        samples = [x / 32768.0 for x in raw]
        row_p = [_goertzel_power(samples, f, self.sample_rate) for f in ROW_FREQS]
        col_p = [_goertzel_power(samples, f, self.sample_rate) for f in COL_FREQS]
        r_idx = max(range(4), key=lambda i: row_p[i])
        c_idx = max(range(4), key=lambda i: col_p[i])
        r_max, c_max = row_p[r_idx], col_p[c_idx]
        r_other = max(row_p[i] for i in range(4) if i != r_idx)
        c_other = max(col_p[i] for i in range(4) if i != c_idx)
        if r_max <= 0.0 or c_max <= 0.0:
            return None
        if r_max < r_other * 6.0 or c_max < c_other * 6.0:
            return None
        if max(r_max, c_max) / max(1e-9, min(r_max, c_max)) > 6.5:
            return None
        total_norm = sum(s * s for s in samples) * n * 0.5
        if (r_max + c_max) < total_norm * 0.35:
            return None
        return KEYPAD[r_idx][c_idx]

    def attach_uac(self, uac) -> None:
        if uac is None:
            return
        self._uac = uac
        self._tap_stop.clear()
        if hasattr(uac, "running") and hasattr(uac, "start"):
            if not uac.running():
                uac.start()
        cursor = uac.pos() if hasattr(uac, "pos") else 0

        def _worker():
            nonlocal cursor
            while not self._tap_stop.is_set():
                try:
                    cur = uac.pos()
                    if cur > cursor:
                        chunk = uac.read(cursor, cur)
                        cursor = cur
                        if chunk:
                            self.feed_pcm(chunk)
                except Exception:
                    pass
                time.sleep(0.02)

        self._tap_thread = threading.Thread(target=_worker, name="dtmf-uac", daemon=True)
        self._tap_thread.start()

    def detach_uac(self) -> None:
        self._tap_stop.set()
        if self._tap_thread is not None:
            self._tap_thread.join(timeout=0.5)
        self._tap_thread = None
        self._tap_q = None
        self._uac = None

    def wait_digit(self, timeout_s: float, stop_evt: threading.Event | None = None) -> str | None:
        deadline = time.monotonic() + max(0.0, timeout_s)
        while True:
            if stop_evt and stop_evt.is_set():
                return None
            rem = deadline - time.monotonic()
            if rem <= 0:
                return None
            try:
                return self._q.get(timeout=min(0.1, rem))
            except queue.Empty:
                continue
