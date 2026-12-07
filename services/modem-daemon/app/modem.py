"""SIMCom A76XX (A7670) AT-port driver.

One reader thread owns the serial port's input and splits it into:
  * responses of the command currently running (one command at a time, under a lock)
  * unsolicited result codes (URCs) -> handed to `on_urc(line)` on a separate worker thread
  * binary payloads announced by "+CFTRANTX: DATA,<len>"

All AT behaviour here follows "A76XX Series AT Command Manual V1.09".
"""
from __future__ import annotations

import logging
import queue
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Iterable

import serial  # pyserial

log = logging.getLogger("modem")

FINAL_OK = ("OK",)
FINAL_ERR_PREFIX = ("ERROR", "+CME ERROR", "+CMS ERROR")
CALL_FINALS = ("NO CARRIER", "BUSY", "NO ANSWER", "NO DIALTONE")

# Lines that are always URCs (also copied into a running command's response when it expects them)
URC_PATTERNS = [
    re.compile(p)
    for p in (
        r"^RING$",
        r"^\+CLIP:",
        r"^\+CLCC:",
        r"^\+CMTI:",
        r"^VOICE CALL:",
        r"^\+CTTS: ?\d",
        r"^\+AUDIOSTATE:",
        r"^\+CREC: ?(crec ?stop|file ?full)",
        r"^NO CARRIER$",
        r"^BUSY$",
        r"^NO ANSWER$",
        r"^MISSED_CALL",
        r"^\+CGEV:",
        r"^\+CPIN:",
        r"^PB DONE",
        r"^SMS DONE",
        r"^\+CEREG:",
        r"^\+CREG:",
        r"^\+QTONEDET:",
    )
]


class ATError(RuntimeError):
    pass


@dataclass
class _Pending:
    command: str
    expect: tuple[str, ...]
    finals: tuple[str, ...]
    lines: list[str] = field(default_factory=list)
    binary: bytearray = field(default_factory=bytearray)
    done: threading.Event = field(default_factory=threading.Event)
    prompt: threading.Event = field(default_factory=threading.Event)
    final: str | None = None


def is_urc(line: str) -> bool:
    return any(p.search(line) for p in URC_PATTERNS)


class Modem:
    def __init__(self, port: str, baud: int = 115200, on_urc: Callable[[str], None] | None = None):
        self.port_name = port
        self.baud = baud
        self.on_urc = on_urc or (lambda line: None)
        self._ser: serial.Serial | None = None
        self._cmd_lock = threading.RLock()
        self._pending: _Pending | None = None
        self._pending_lock = threading.Lock()
        self._buf = bytearray()
        self._binary_left = 0
        self._urc_q: queue.Queue[str] = queue.Queue()
        self._stop = threading.Event()
        self.connected = threading.Event()

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        threading.Thread(target=self._reader_loop, name="at-reader", daemon=True).start()
        threading.Thread(target=self._urc_loop, name="at-urc", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        if self._ser:
            try:
                self._ser.close()
            except Exception:
                pass

    def _open(self) -> None:
        self._ser = serial.Serial(self.port_name, self.baud, timeout=0.2, rtscts=False, dsrdtr=False)
        self._buf.clear()
        self._binary_left = 0
        self.connected.set()
        log.info("opened %s", self.port_name)

    def _reader_loop(self) -> None:
        while not self._stop.is_set():
            if self._ser is None or not self._ser.is_open:
                try:
                    self._open()
                except Exception as e:  # port missing, permission, busy...
                    self.connected.clear()
                    log.warning("cannot open %s: %s (retry in 5s)", self.port_name, e)
                    time.sleep(5)
                    continue
            try:
                data = self._ser.read(4096)
            except Exception as e:
                log.error("serial read failed: %s", e)
                self.connected.clear()
                try:
                    self._ser.close()
                except Exception:
                    pass
                self._ser = None
                self._fail_pending("serial port lost")
                time.sleep(2)
                continue
            if data:
                self._feed(data)

    # ------------------------------------------------------------------ parsing
    def _feed(self, data: bytes) -> None:
        self._buf.extend(data)
        while True:
            if self._binary_left > 0:
                if not self._buf:
                    return
                take = min(self._binary_left, len(self._buf))
                chunk = bytes(self._buf[:take])
                del self._buf[:take]
                self._binary_left -= take
                with self._pending_lock:
                    if self._pending is not None:
                        self._pending.binary.extend(chunk)
                continue

            # data-entry prompt ("> ") has no line terminator
            stripped = self._buf.lstrip(b"\r\n")
            if stripped.startswith(b">"):
                with self._pending_lock:
                    p = self._pending
                if p is not None and not p.prompt.is_set():
                    del self._buf[: len(self._buf) - len(stripped) + 1]
                    if self._buf.startswith(b" "):
                        del self._buf[:1]
                    p.prompt.set()
                    continue

            idx = self._buf.find(b"\n")
            if idx < 0:
                return
            raw = bytes(self._buf[:idx])
            del self._buf[: idx + 1]
            line = raw.decode("utf-8", errors="replace").strip("\r ")
            if line:
                self._handle_line(line)

    def _handle_line(self, line: str) -> None:
        m = re.match(r"^\+CFTRANTX: ?DATA, ?(\d+)", line)
        if m:
            self._binary_left = int(m.group(1))
            # the payload starts right after this line's CRLF
            return

        with self._pending_lock:
            p = self._pending

        urc = is_urc(line)
        if urc:
            log.info("URC %s", line)
            self._urc_q.put(line)

        if p is None:
            if not urc:
                log.debug("unsolicited (ignored): %s", line)
            return

        if line == p.command:  # echo
            return
        if line in FINAL_OK or line in p.finals:
            p.final = line
            p.done.set()
            return
        if line.startswith(FINAL_ERR_PREFIX):
            p.final = line
            p.done.set()
            return
        if urc and not any(line.startswith(e) for e in p.expect):
            return
        p.lines.append(line)

    def _fail_pending(self, why: str) -> None:
        with self._pending_lock:
            p = self._pending
        if p:
            p.final = f"ERROR {why}"
            p.done.set()

    def _urc_loop(self) -> None:
        while not self._stop.is_set():
            try:
                line = self._urc_q.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self.on_urc(line)
            except Exception:
                log.exception("URC handler failed for %r", line)

    # ------------------------------------------------------------------ commands
    def cmd(
        self,
        command: str,
        timeout: float = 10.0,
        expect: Iterable[str] = (),
        finals: Iterable[str] = (),
        data: bytes | None = None,
        data_chunk: int = 1024,
        data_delay: float = 0.02,
        check: bool = True,
    ) -> _Pending:
        """Run one AT command. If `data` is given, wait for the '>' prompt and send it."""
        if not self.connected.wait(timeout=1):
            raise ATError("modem port not connected")
        with self._cmd_lock:
            p = _Pending(command=command, expect=tuple(expect), finals=tuple(finals))
            with self._pending_lock:
                self._pending = p
            try:
                log.debug(">> %s", command)
                self._ser.write((command + "\r").encode())
                if data is not None:
                    if not p.prompt.wait(timeout=10):
                        raise ATError(f"{command}: no '>' prompt")
                    for i in range(0, len(data), data_chunk):
                        self._ser.write(data[i : i + data_chunk])
                        self._ser.flush()
                        if data_delay:
                            time.sleep(data_delay)
                if not p.done.wait(timeout=timeout):
                    raise ATError(f"{command}: timeout after {timeout}s")
            finally:
                with self._pending_lock:
                    self._pending = None
            log.debug("<< %s %s", p.final, p.lines)
            if check and (p.final is None or p.final.startswith(("ERROR", "+CME", "+CMS"))):
                raise ATError(f"{command}: {p.final} {p.lines}")
            return p

    def query(self, command: str, prefix: str, timeout: float = 10.0) -> list[str]:
        p = self.cmd(command, timeout=timeout, expect=(prefix,))
        return [l for l in p.lines if l.startswith(prefix)]

    def raw(self, command: str, timeout: float = 10.0) -> dict:
        """Diagnostics: run a command and return everything (no raise)."""
        p = self.cmd(command, timeout=timeout, check=False, expect=("+", ""))
        return {"final": p.final, "lines": p.lines}
