"""Very small A7670 simulator on a pseudo-terminal, for testing modem-daemon without hardware.

Usage: python fake_modem.py /tmp/fake-tty     (creates a symlink to the pty slave)
Control (write a line to the FIFO /tmp/fake-tty.ctl):
  ring <number>      simulate an incoming call
  sms <number> <txt> simulate an incoming SMS (stored at index 1, +CMTI sent)
  remote_hangup      the other party hangs up
"""
import os
import pty
import re
import sys
import threading
import time

from gsmmodem.pdu import encodeSmsSubmitPdu  # noqa: F401  (only to make sure lib exists)

link = sys.argv[1]
master, slave = pty.openpty()
import tty
tty.setraw(slave)
if os.path.lexists(link):
    os.remove(link)
os.symlink(os.ttyname(slave), link)
ctl = link + ".ctl"
if not os.path.exists(ctl):
    os.mkfifo(ctl)

files = {}
stored_sms = {}
state = {"call": None, "echo": True}
lock = threading.Lock()


def out(s: str | bytes):
    with lock:
        os.write(master, s if isinstance(s, bytes) else s.encode())


def urc(s):
    out(f"\r\n{s}\r\n")


def ok():
    out("\r\nOK\r\n")


def deliver_pdu(number: str, text: str) -> str:
    """Build an SMS-DELIVER PDU (UCS2) by hand."""
    num = number.lstrip("+")
    toa = "91" if number.startswith("+") else "81"
    digits = num + ("F" if len(num) % 2 else "")
    sw = "".join(digits[i + 1] + digits[i] for i in range(0, len(digits), 2))
    ud = text.encode("utf-16-be").hex().upper()
    ts = "62115060000000"
    return "00" + "04" + f"{len(num):02X}" + toa + sw + "00" + "08" + ts + f"{len(ud)//2:02X}" + ud


def call_up(direction, number):
    state["call"] = {"dir": direction, "num": number, "stat": 0}
    urc("VOICE CALL: BEGIN")
    urc(f'+CLCC: 1,{direction},0,0,0,"{number}",129,""')


def call_down():
    if state["call"]:
        c = state["call"]
        state["call"] = None
        urc(f'+CLCC: 1,{c["dir"]},6,0,0,"{c["num"]}",129,""')
        urc("VOICE CALL: END: 000010")
        urc("NO CARRIER")


def handle(cmd: str, rx):
    c = cmd.strip()
    if state["echo"]:
        out(c + "\r")
    u = c.upper()
    if u == "ATE0":
        state["echo"] = False
        return ok()
    if u in ("AT", "AT+CMEE=2", "AT+CMGF=0", "AT+CNMI=2,1,0,0,0", "AT+CLIP=1", "AT+CLCC=1", "AT+CDTAM=1") \
            or u.startswith("AT+FSCD"):
        return ok()
    if u.startswith("AT+FSDEL="):
        name = c.split("=", 1)[1]
        return ok() if files.pop("c:/" + name, None) is not None else out("\r\nERROR\r\n")
    if u == "AT+CSQ":
        return out("\r\n+CSQ: 23,99\r\n\r\nOK\r\n")
    if u == "AT+COPS?":
        return out('\r\n+COPS: 0,2,"46011",7\r\n\r\nOK\r\n')
    if u == "AT+CPIN?":
        return out("\r\n+CPIN: READY\r\n\r\nOK\r\n")
    if u == "AT+CPSI?":
        return out("\r\n+CPSI: LTE,Online,460-11,0x0000,1,1,EUTRAN-BAND3,1825,5,5,-80,-1000,-700,15\r\n\r\nOK\r\n")
    if u == "AT+CMGL=4":
        s = "".join(f"\r\n+CMGL: {i},0,,{len(p)//2}\r\n{p}" for i, p in stored_sms.items())
        return out(s + "\r\n\r\nOK\r\n")
    m = re.match(r"AT\+CMGR=(\d+)", u)
    if m:
        p = stored_sms.get(int(m.group(1)))
        return out(f"\r\n+CMGR: 0,,{len(p)//2}\r\n{p}\r\n\r\nOK\r\n") if p else out("\r\n+CMS ERROR: 321\r\n")
    m = re.match(r"AT\+CMGD=(\d+)", u)
    if m:
        stored_sms.pop(int(m.group(1)), None)
        return ok()
    m = re.match(r"AT\+CMGS=(\d+)", u)
    if m:
        out("\r\n> ")
        data = rx.read_until(b"\x1a")
        print("SMS PDU:", data[:-1].decode(), flush=True)
        return out("\r\n+CMGS: 12\r\n\r\nOK\r\n")
    m = re.match(r"ATD([+\d]+);", u)
    if m:
        ok()
        urc(f'+CLCC: 1,0,2,0,0,"{m.group(1)}",129,""')
        threading.Timer(1.0, lambda: urc(f'+CLCC: 1,0,3,0,0,"{m.group(1)}",129,""')).start()
        threading.Timer(2.0, lambda: call_up(0, m.group(1))).start()
        return
    if u in ("ATA", "ATA;"):
        if state["call"] and state["call"]["stat"] == 4:
            ok()
            call_up(1, state["call"]["num"])
        else:
            out("\r\nNO CARRIER\r\n")
        return
    if u == "AT+CHUP":
        ok()
        call_down()
        return
    m = re.match(r'AT\+CTTS=1,"([0-9A-F]+)"', u)
    if m:
        text = bytes.fromhex(m.group(1)).decode("utf-16-be")
        print("TTS:", text, flush=True)
        out("\r\n+CTTS:\r\n\r\nOK\r\n")
        threading.Timer(0.5, lambda: urc("+CTTS: 0")).start()
        return
    if u.startswith("AT+CTTS=0") or u == "AT+CCMXSTOP":
        return ok()
    if u.startswith("AT+VTS="):
        return ok()
    m = re.match(r'AT\+CFTRANRX="([^"]+)",(\d+)', c, re.I)
    if m:
        out("\r\n>")
        n = int(m.group(2))
        data = rx.read_n(n)
        files[m.group(1).lower()] = data
        print("UPLOADED", m.group(1), len(data), flush=True)
        return ok()
    m = re.match(r'AT\+CCMXPLAY="([^"]+)",1,0', c, re.I)
    if m:
        if m.group(1).lower() not in files:
            return out("\r\nERROR\r\n")
        out("\r\n+CCMXPLAY:\r\n\r\nOK\r\n")
        urc("+AUDIOSTATE: audio play")
        threading.Timer(0.5, lambda: urc("+AUDIOSTATE: audio play stop")).start()
        return
    m = re.match(r'AT\+CREC=2,"([^"]+)"', c, re.I)
    if m:
        state["rec"] = m.group(1).lower()
        return out("\r\n+CREC:2\r\n\r\nOK\r\n")
    if u == "AT+CREC=0":
        if state.get("rec"):
            files[state.pop("rec")] = b"RIFF" + b"\x00" * 3000  # fake wav
            out("\r\n+CREC:0\r\n\r\nOK\r\n")
            urc("+CREC: crec stop")
        else:
            out("\r\n+CREC:0\r\n\r\nOK\r\n")
        return
    m = re.match(r'AT\+CFTRANTX="([^"]+)"', c, re.I)
    if m:
        data = files.get(m.group(1).lower())
        if data is None:
            return out("\r\nERROR\r\n")
        for i in range(0, len(data), 1024):
            ch = data[i:i + 1024]
            out(f"\r\n+CFTRANTX: DATA,{len(ch)}\r\n".encode() + ch)
        return out("\r\n+CFTRANTX: 0\r\n\r\nOK\r\n")
    out("\r\nERROR\r\n")


class Rx:
    def __init__(self):
        self.buf = b""

    def _fill(self):
        self.buf += os.read(master, 4096)

    def read_line(self):
        while b"\r" not in self.buf:
            self._fill()
        line, _, self.buf = self.buf.partition(b"\r")
        self.buf = self.buf.lstrip(b"\n")
        return line.decode(errors="replace")

    def read_until(self, tok):
        while tok not in self.buf:
            self._fill()
        i = self.buf.index(tok) + len(tok)
        d, self.buf = self.buf[:i], self.buf[i:]
        return d

    def read_n(self, n):
        while len(self.buf) < n:
            self._fill()
        d, self.buf = self.buf[:n], self.buf[n:]
        return d


def control():
    while True:
        with open(ctl) as f:
            for line in f:
                parts = line.strip().split(" ", 2)
                if parts[0] == "ring":
                    state["call"] = {"dir": 1, "num": parts[1], "stat": 4}
                    urc("RING")
                    urc(f'+CLIP: "{parts[1]}",129,"",0,"",0')
                    urc(f'+CLCC: 1,1,4,0,0,"{parts[1]}",129,""')
                elif parts[0] == "sms":
                    stored_sms[1] = deliver_pdu(parts[1], parts[2])
                    urc('+CMTI: "SM",1')
                elif parts[0] == "remote_hangup":
                    call_down()


threading.Thread(target=control, daemon=True).start()
rx = Rx()
print("fake modem on", link, flush=True)
while True:
    line = rx.read_line()
    if line.strip():
        handle(line, rx)
