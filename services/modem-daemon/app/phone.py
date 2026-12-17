"""Phone service on top of the A76XX / Quectel EC2x AT driver: SMS, calls, in-call TTS/playback/recording, events."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import subprocess
import tempfile
import threading
import time
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, asdict
from pathlib import Path

from gsmmodem.pdu import decodeSmsPdu, encodeSmsSubmitPdu, Concatenation

from modem import ATError, Modem
from recorder import RecordingManager
from sms_utils import advise_smsc, extract_verification_code, parse_cimi_response, parse_csca_response
from tts_cache import TtsPcmCache
from uac import UacAudio, find_card, RATE as UAC_RATE
from webhooks import WebhookQueue

log = logging.getLogger("phone")

_END_REASON_RANK = {
    "hangup": 1,
    "no_carrier": 2,
    "busy": 2,
    "no_answer": 2,
    "local_hangup": 3,
    "lease_expired": 3,
    "dial_error": 3,
    "modem_reset": 3,
}

MODULE_PLAY_BASE = "c:/agent_play"
PLAY_FORMAT = os.environ.get("PLAY_FORMAT", "mp3")   # mp3 | wav | amr
MODULE_REC_FILE = "c:/agent_rec.wav"
MAX_UPLOAD_BYTES = 190_000          # manual: ~200KB per AT+CFTRANRX over USB
MAX_LISTEN_SECONDS = 45             # manual: WAV recording max 768KB (8kHz/16bit ~ 48s)

CALL_STATES = {0: "active", 1: "held", 2: "dialing", 3: "alerting", 4: "incoming", 5: "waiting", 6: "ended"}


def env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


class CallConflictError(RuntimeError):
    """Raised when the single SIM line is busy with another call."""


class CallOwnershipError(PermissionError):
    """Raised when a client attempts to control a call owned by another client."""


_HERMES_OWNERS = frozenset({"hermes", "hermes-legacy"})


def _same_owner(owner: str | None, client_id: str | None) -> bool:
    if not owner or not client_id:
        return False
    if owner == client_id:
        return True
    return owner in _HERMES_OWNERS and client_id in _HERMES_OWNERS


@dataclass
class CallState:
    call_id: str | None = None
    direction: str | None = None      # "out" | "in"
    number: str | None = None
    state: str = "idle"               # idle|dialing|alerting|incoming|active|ended
    started_at: float | None = None
    answered_at: float | None = None
    ended_at: float | None = None
    end_reason: str | None = None
    end_evidence: str | None = None
    owner_client_id: str | None = None
    lease_expires_at: float | None = None
    priority: str = "normal"          # owner | incoming | normal
    recording_id: str | None = None
    recording_path: str | None = None
    recording_url: str | None = None


class Phone:
    def __init__(self, port: str, data_dir: str):
        self.data = Path(data_dir)
        (self.data / "recordings").mkdir(parents=True, exist_ok=True)
        self.db_path = self.data / "phone.db"
        self._db_lock = threading.Lock()
        self.listeners: list = []          # callables(etype, data) run on every event (e.g. owner auto-answer)
        self._dtmf_cb = None
        self.ivr = None
        self._init_db()

        self.allowed = {n.strip() for n in os.environ.get("ALLOWED_NUMBERS", "").split(",") if n.strip()}
        self.max_sms_h = env_int("MAX_SMS_PER_HOUR", 20)
        self.max_calls_h = env_int("MAX_CALLS_PER_HOUR", 20)
        self.call_lease_ttl = env_int("CALL_LEASE_TTL_S", 900)
        self.owner_number = "".join(ch for ch in os.environ.get("OWNER_NUMBER", "") if ch.isdigit())[-11:]
        self.webhook = os.environ.get("WEBHOOK_URL", "").strip()
        self.webhook_token = os.environ.get("WEBHOOK_TOKEN", "").strip()
        self.webhook_secret = os.environ.get("WEBHOOK_SECRET", "").strip()   # Hermes generic HMAC V2
        self.webhook_events = {e.strip() for e in os.environ.get(
            "WEBHOOK_EVENTS", "incoming_call,sms_received,missed_call").split(",") if e.strip()}
        self.webhooks_file = Path(os.environ.get("WEBHOOKS_FILE", str(self.data / "webhooks.yaml")))
        self._webhooks_mtime = -1.0
        self._extra_webhooks: list[dict] = []
        self.asr_local = os.environ.get("ASR_LOCAL_MODEL", "").strip()          # e.g. small / medium
        self._whisper = None
        self._whisper_lock = threading.Lock()
        self.asr_url = os.environ.get("ASR_URL", "").strip()
        self.asr_model = os.environ.get("ASR_MODEL", "whisper-1")
        self.asr_key = os.environ.get("ASR_API_KEY", "").strip()
        self.asr_lang = os.environ.get("ASR_LANGUAGE", "zh")
        self.tts_url = os.environ.get("TTS_URL", "").strip()
        self.tts_model = os.environ.get("TTS_MODEL", "tts-1")
        self.tts_voice = os.environ.get("TTS_VOICE", "alloy")
        self.tts_key = os.environ.get("TTS_API_KEY", "").strip()
        self.tts_engine = os.environ.get("TTS_ENGINE", "").strip().lower()
        self.volc_key = os.environ.get("VOLC_API_KEY", "").strip()
        self.volc_voice = os.environ.get("VOLC_TTS_VOICE", "saturn_zh_female_keainvsheng_tob").strip()
        self.volc_resource = os.environ.get("VOLC_TTS_RESOURCE", "seed-tts-2.0").strip()
        self.volc_url = os.environ.get("VOLC_TTS_URL", "https://openspeech.bytedance.com/api/v3/tts/unidirectional").strip()
        self.asr_engine = os.environ.get("ASR_ENGINE", "").strip().lower()
        self.volc_asr_url = os.environ.get(
            "VOLC_ASR_URL",
            "https://openspeech.bytedance.com/api/v3/auc/bigmodel/recognize/flash",
        ).strip()
        self.volc_asr_resource = os.environ.get("VOLC_ASR_RESOURCE", "volc.seedasr.auc").strip()

        self.call = CallState()
        self._call_preload_text: str = ""
        self._call_preload_call_id: str | None = None
        self._call_has_spoken: bool = False
        self._hangup_requested_call_id: str | None = None
        self._call_cv = threading.Condition()
        self._audio_done = threading.Event()   # +CTTS: 0 / +AUDIOSTATE: audio play stop
        self._rec_done = threading.Event()     # +CREC: crec stop / file full
        self._event_cv = threading.Condition()
        self._sms_jobs: list[int] = []
        self._sms_cv = threading.Condition()

        self.kind = os.environ.get("MODEM_KIND", "auto").lower()   # auto | a76xx | ec20
        self.uac: UacAudio | None = None
        self._pcmv_on = False
        self._audio_lock = threading.Lock()
        self.recorder = RecordingManager(self.data)
        self.tts_cache = TtsPcmCache(
            self.data / "tts_cache",
            synth_fn=self._synth_pcm8k,
            identity_fn=self._tts_cache_identity,
            mem_max_items=env_int("TTS_CACHE_MEM_ITEMS", 64),
            disk_max_files=env_int("TTS_CACHE_MAX_FILES", 500),
        )
        self.modem = Modem(port, on_urc=self._on_urc)
        backoff_env = os.environ.get("WEBHOOK_BACKOFF_S", "").strip()
        backoff_s = tuple(int(x) for x in backoff_env.split(",") if x.strip()) if backoff_env else None
        wh_kwargs = {"backoff_s": backoff_s} if backoff_s else {}
        self.webhook_queue = WebhookQueue(self._conn, self._db_lock, self._resolve_webhook_target, **wh_kwargs)

    # ================================================================== storage
    def _init_db(self) -> None:
        with self._conn() as c:
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, type TEXT, data TEXT);
                CREATE TABLE IF NOT EXISTS sms(id INTEGER PRIMARY KEY AUTOINCREMENT, direction TEXT, number TEXT,
                    text TEXT, ts REAL, sent_ts TEXT, status TEXT, client_id TEXT DEFAULT '', verification_code TEXT DEFAULT '');
                CREATE TABLE IF NOT EXISTS sms_parts(ref INTEGER, number TEXT, total INTEGER, seq INTEGER, text TEXT,
                    sent_ts TEXT, ts REAL, PRIMARY KEY(ref, number, seq));
                CREATE TABLE IF NOT EXISTS usage(ts REAL, kind TEXT, number TEXT, client_id TEXT DEFAULT '');
                CREATE TABLE IF NOT EXISTS audit_log(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, client_id TEXT,
                    action TEXT, target TEXT, call_id TEXT, ok INTEGER, status_code INTEGER, detail TEXT);
                """
            )
            for tbl in ("sms", "usage"):
                cols = {r["name"] for r in c.execute(f"PRAGMA table_info({tbl})").fetchall()}
                if "client_id" not in cols:
                    c.execute(f"ALTER TABLE {tbl} ADD COLUMN client_id TEXT DEFAULT ''")
                if tbl == "sms" and "verification_code" not in cols:
                    c.execute("ALTER TABLE sms ADD COLUMN verification_code TEXT DEFAULT ''")
            c.commit()

    def audit(self, client_id: str, action: str, target: str = "", call_id: str = "",
              ok: bool = True, status_code: int = 200, detail: str = "") -> None:
        try:
            self._exec(
                "INSERT INTO audit_log(ts,client_id,action,target,call_id,ok,status_code,detail) VALUES(?,?,?,?,?,?,?,?)",
                (time.time(), client_id or "", action, (target or "")[:200], call_id or "",
                 1 if ok else 0, int(status_code), (detail or "")[:300]),
            )
        except Exception as e:
            log.warning("audit insert failed: %s", e)

    def audit_tail(self, limit: int = 50, client_id: str | None = None) -> list[dict]:
        if client_id:
            rows = self._exec(
                "SELECT * FROM audit_log WHERE client_id=? ORDER BY id DESC LIMIT ?",
                (client_id, limit),
            )
        else:
            rows = self._exec("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,))
        return [dict(r) for r in rows]

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.db_path, timeout=10)
        c.row_factory = sqlite3.Row
        return c

    def _exec(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self._db_lock, self._conn() as c:
            cur = c.execute(sql, args)
            rows = cur.fetchall()
            c.commit()
            return rows

    # ================================================================== events
    def emit(self, etype: str, **data) -> None:
        with self._db_lock, self._conn() as c:
            cur = c.execute("INSERT INTO events(ts,type,data) VALUES(?,?,?)", (time.time(), etype, json.dumps(data, ensure_ascii=False)))
            eid = cur.lastrowid
            c.commit()
        log.info("event %s %s", etype, data)
        for cb in list(getattr(self, "listeners", [])):
            try:
                cb(etype, data)
            except Exception as e:
                log.warning("event listener failed: %s", e)
        with self._event_cv:
            self._event_cv.notify_all()
        payload = {"id": eid, "type": etype, **data}
        if self.webhook and etype in self.webhook_events:
            self.enqueue_webhook(etype, payload, "primary", self.webhook)
        # Optional read-only multicast subscribers from /data/webhooks.yaml (never dispatches control events)
        if etype in ("sms_received", "missed_call", "call_ended", "job_done"):
            for sub in self._load_extra_webhooks():
                if etype in sub["events"]:
                    self.enqueue_webhook(etype, payload, f"sub:{sub['id']}", sub["url"])

    def _load_extra_webhooks(self) -> list[dict]:
        try:
            mtime = self.webhooks_file.stat().st_mtime
        except FileNotFoundError:
            self._extra_webhooks = []
            self._webhooks_mtime = 0.0
            return []
        if mtime == self._webhooks_mtime:
            return self._extra_webhooks
        try:
            import yaml
            raw = yaml.safe_load(self.webhooks_file.read_text(encoding="utf-8")) or {}
            subs = raw.get("subscribers", []) if isinstance(raw, dict) else []
            parsed = []
            for idx, s in enumerate(subs):
                if isinstance(s, dict) and s.get("enabled", True) and s.get("url"):
                    evs = set(s.get("events") or ["sms_received", "missed_call", "call_ended", "job_done"])
                    # Strip control-plane events to keep Hermes as sole incoming answer owner
                    evs.discard("incoming_call")
                    evs.discard("phone_task")
                    sub_id = str(s.get("id") or f"sub-{idx}").strip()
                    parsed.append({
                        "id": sub_id,
                        "url": str(s["url"]).strip(),
                        "token": str(s.get("token", "") or "").strip(),
                        "secret": str(s.get("secret", "") or "").strip(),
                        "events": evs,
                    })
            self._extra_webhooks = parsed
            self._webhooks_mtime = mtime
        except Exception as e:
            log.warning("failed to load %s: %s", self.webhooks_file, e)
        return self._extra_webhooks

    def _resolve_webhook_target(self, target_key: str, fallback_url: str) -> tuple[str, str, str]:
        if target_key == "primary":
            return (self.webhook or fallback_url, self.webhook_token, self.webhook_secret)
        if target_key == "task":
            task_url = os.environ.get("TASK_WEBHOOK_URL", "").strip() or fallback_url
            return (task_url, self.webhook_token, self.webhook_secret)
        if target_key.startswith("sub:"):
            sid = target_key[4:]
            for sub in self._load_extra_webhooks():
                if sub["id"] == sid or sub["url"] == fallback_url:
                    return (sub["url"], sub.get("token", ""), sub.get("secret", ""))
        return (fallback_url, "", "")

    def enqueue_webhook(self, event_type: str, payload: dict, target_key: str, url: str) -> int:
        return self.webhook_queue.enqueue(event_type, payload, target_key, url)

    def webhook_deliveries(self, status: str | None = None, limit: int = 50) -> list[dict]:
        return self.webhook_queue.list_deliveries(status=status, limit=limit)

    def retry_webhook_delivery(self, delivery_id: int) -> dict | None:
        return self.webhook_queue.retry_delivery(delivery_id)

    def webhook_stats(self) -> dict[str, int]:
        return self.webhook_queue.stats()

    def events(self, since_id: int = 0, wait_s: float = 0, limit: int = 50) -> list[dict]:
        deadline = time.time() + max(0.0, min(wait_s, 300))
        while True:
            rows = self._exec("SELECT * FROM events WHERE id>? ORDER BY id LIMIT ?", (since_id, limit))
            if rows or time.time() >= deadline:
                return [{"id": r["id"], "ts": r["ts"], "type": r["type"], **json.loads(r["data"])} for r in rows]
            with self._event_cv:
                self._event_cv.wait(timeout=min(5, max(0.1, deadline - time.time())))

    # ================================================================== startup
    def start(self) -> None:
        self.modem.start()
        self.webhook_queue.start()
        self.recorder.start()
        threading.Thread(target=self._sms_worker, name="sms-worker", daemon=True).start()
        threading.Thread(target=self._init_loop, name="modem-init", daemon=True).start()
        threading.Thread(target=self.warm_asr, name="asr-warm", daemon=True).start()
        threading.Thread(target=self._clcc_poller, name="clcc-poll", daemon=True).start()

    def _init_loop(self) -> None:
        # (re)initialise whenever the port (re)connects
        was = False
        while True:
            now = self.modem.connected.wait(timeout=5)
            if now and not was:
                try:
                    self._init_modem()
                except Exception as e:
                    log.error("modem init failed: %s", e)
                    time.sleep(5)
                    continue
            was = now
            time.sleep(2)
            if not self.modem.connected.is_set():
                was = False

    def _init_modem(self) -> None:
        m = self.modem
        m.cmd("AT", timeout=3, check=False)
        m.cmd("ATE0", timeout=3, check=False)
        if self.kind == "auto" or getattr(self, "_auto_kind", False):
            self._auto_kind = True
            ati = " ".join(m.cmd("ATI", timeout=5, check=False, expect=("",)).lines)
            self.kind = "ec20" if "Quectel" in ati else "a76xx"
            log.info("modem kind: %s (%s)", self.kind, ati)
        if self.ec20:
            init = ("ATE0", "AT+CMEE=2", "AT+CMGF=0", "AT+CNMI=2,1,0,0,0", "AT+CLIP=1",
                    'AT+QURCCFG="urcport","usbat"', "AT+QPCMV=0")
            card = find_card()
            if card:
                if self.uac:
                    self.uac.stop()
                self.uac = UacAudio(card)
                log.info("UAC sound card: %s", card)
            else:
                self.uac = None
                log.error("no EC2x USB sound card found: run AT+QCFG=\"usbcfg\",...,1 to enable UAC")
        else:
            init = ("ATE0", "AT+CMEE=2", "AT+CMGF=0", "AT+CNMI=2,1,0,0,0", "AT+CLIP=1", "AT+CLCC=1")
        for c in init:
            try:
                m.cmd(c, timeout=5)
            except ATError as e:
                log.warning("init: %s", e)
        log.info("modem initialised")
        self.modem_epoch = getattr(self, "modem_epoch", 0) + 1   # module files may be gone after a reset
        self._end_call("modem_reset", evidence="modem_reset")         # a call cannot survive a modem reboot
        self.emit("modem_ready")
        _smsc, smsc_advice = self._check_smsc_advisory()
        if smsc_advice:
            log.warning(
                "China Telecom CDMA SMSC %s detected; LTE gateway %s recommended (%s)",
                smsc_advice["current"], smsc_advice["recommended"], smsc_advice["write_command"],
            )
            self.emit("smsc_warning", **smsc_advice)
        # pick up SMS that arrived while we were offline
        try:
            p = m.cmd("AT+CMGL=4", timeout=30, expect=("+CMGL:", ""))
            idxs = []
            for i, line in enumerate(p.lines):
                mm = re.match(r"^\+CMGL: ?(\d+),", line)
                if mm and i + 1 < len(p.lines):
                    idxs.append((int(mm.group(1)), p.lines[i + 1]))
            for idx, pdu in idxs:
                self._store_incoming_pdu(pdu)
                m.cmd(f"AT+CMGD={idx}", timeout=10, check=False)
        except ATError as e:
            log.warning("CMGL sweep failed: %s", e)

    def _check_smsc_advisory(self) -> tuple[str | None, dict[str, str] | None]:
        imsi = None
        smsc = None
        try:
            p_imsi = self.modem.cmd("AT+CIMI", timeout=5, check=False, expect=("",))
            imsi = parse_cimi_response(p_imsi.lines)
        except ATError:
            pass
        try:
            smsc = parse_csca_response(self.modem.query("AT+CSCA?", "+CSCA:", timeout=5))
        except ATError:
            pass
        return smsc, advise_smsc(imsi, smsc)

    def status(self) -> dict:
        out = {"port": self.modem.port_name, "connected": self.modem.connected.is_set(), "call": asdict(self.call)}
        if not out["connected"]:
            return out
        out["kind"] = self.kind
        if self.ec20:
            out["uac_card"] = self.uac.card if self.uac else None
            out["uac_play_stream"] = self.uac.play_stream_running() if self.uac else False
        out["tts_cache"] = self.tts_cache.stats()
        out["tts_active"] = {"engine": self._tts_cache_identity()[0], "model": self._tts_cache_identity()[1], "voice": self._tts_cache_identity()[2]}
        out["asr_active"] = (
            {"engine": "volc", "resource": self.volc_asr_resource}
            if self._is_volc_asr()
            else ({"engine": "local", "model": self.asr_local} if self.asr_local else {"engine": "remote", "model": self.asr_model})
        )
        extra = ((("system", "AT+QNWINFO", "+QNWINFO:"), ("volte", 'AT+QCFG="ims"', "+QCFG:")) if self.ec20
                 else (("system", "AT+CPSI?", "+CPSI:"),))
        for key, c, pre in (("signal", "AT+CSQ", "+CSQ:"), ("operator", "AT+COPS?", "+COPS:"),
                            ("sim", "AT+CPIN?", "+CPIN:")) + extra:
            try:
                out[key] = self.modem.query(c, pre, timeout=5)
            except ATError as e:
                out[key] = str(e)
        smsc, smsc_advice = self._check_smsc_advisory()
        if smsc:
            out["smsc"] = smsc
        if smsc_advice:
            out["smsc_warning"] = smsc_advice
        return out

    def set_dtmf_callback(self, cb) -> None:
        self._dtmf_cb = cb

    # ================================================================== URCs
    def _on_urc(self, line: str) -> None:
        if line.startswith("+QTONEDET:"):
            cb = self._dtmf_cb
            if cb:
                try:
                    cb(line)
                except Exception as e:
                    log.warning("dtmf callback failed: %s", e)
            return
        if line == "RING":
            with self._call_cv:
                if self.call.state in ("idle", "ended"):
                    self._new_call("in", None, "incoming")
            return
        m = re.match(r'^\+CLIP: ?"([^"]*)"', line)
        if m:
            with self._call_cv:
                first = self.call.number is None
                if self.call.state in ("idle", "ended"):
                    self._new_call("in", m.group(1), "incoming")
                    first = True
                self.call.number = m.group(1)
            if first:
                self.emit("incoming_call", call_id=self.call.call_id, number=m.group(1))
            return
        m = re.match(r'^\+CLCC: ?(\d+),(\d),(\d),(\d),(\d)(?:,"([^"]*)")?', line)
        if m and m.group(4) == "0":          # mode 0 = voice (EC2x also lists data/IMS sessions)
            st = CALL_STATES.get(int(m.group(3)), "unknown")
            direction = "in" if m.group(2) == "1" else "out"
            if st == "ended":
                self._end_call("hangup", evidence="clcc:ended")
            else:
                with self._call_cv:
                    if self.call.state in ("idle", "ended"):
                        self._new_call(direction, m.group(6), st)
                    if m.group(6):
                        self.call.number = m.group(6)
                    self._set_state(st)
            return
        if line.startswith("VOICE CALL: BEGIN"):
            with self._call_cv:
                self._set_state("active")
            return
        if line.startswith("VOICE CALL: END") or line in ("NO CARRIER", "BUSY", "NO ANSWER"):
            reason = {"NO CARRIER": "no_carrier", "BUSY": "busy", "NO ANSWER": "no_answer"}.get(line, "hangup")
            self._end_call(reason, evidence=f"urc:{line.split(':', 1)[0]}")
            return
        if line.startswith("MISSED_CALL"):
            self.emit("missed_call", raw=line)
            return
        m = re.match(r'^\+CMTI: ?"?(\w+)"?,(\d+)', line)
        if m:
            with self._sms_cv:
                self._sms_jobs.append(int(m.group(2)))
                self._sms_cv.notify()
            return
        if re.match(r"^\+CTTS: ?\d", line) or line.startswith("+AUDIOSTATE: audio play stop") \
                or line.replace(" ", "").startswith("+AUDIOSTATE:audioplaystop"):
            self._audio_done.set()
            return
        if re.match(r"^\+CREC: ?(crec ?stop|file ?full)", line):
            self._rec_done.set()
            return

    def _new_call(self, direction: str, number: str | None, state: str,
                  owner_client_id: str | None = None, priority: str | None = None) -> None:
        if owner_client_id is None and direction == "in":
            owner_client_id = "hermes"
        if priority is None:
            num_norm = "".join(ch for ch in (number or "") if ch.isdigit())[-11:]
            if direction == "in" and self.owner_number and num_norm == self.owner_number:
                priority = "owner"
            elif direction == "in":
                priority = "incoming"
            else:
                priority = "normal"
        now = time.time()
        self.call = CallState(
            call_id=uuid.uuid4().hex[:12],
            direction=direction,
            number=number,
            state=state,
            started_at=now,
            owner_client_id=owner_client_id,
            lease_expires_at=now + self.call_lease_ttl,
            priority=priority,
        )
        self._call_preload_text = ""
        self._call_preload_call_id = self.call.call_id
        self._call_has_spoken = False
        self._hangup_requested_call_id = None
        self._call_cv.notify_all()

    def consume_unspoken_preload(self, call_id: str | None = None) -> str:
        """Return and clear this call's preloaded text if nothing has been spoken yet."""
        with self._call_cv:
            if self._call_has_spoken:
                return ""
            if call_id is not None and self._call_preload_call_id != call_id:
                return ""
            text = self._call_preload_text
            self._call_preload_text = ""
            return text

    def require_call_owner(self, client_id: str | None, is_admin: bool = False,
                           allow_admin_override: bool = False) -> None:
        if not client_id:
            return
        with self._call_cv:
            if self.call.state in ("idle", "ended"):
                return
            owner = self.call.owner_client_id
            if owner is None or _same_owner(owner, client_id):
                self.call.lease_expires_at = time.time() + self.call_lease_ttl
                return
            if allow_admin_override and is_admin:
                return
            raise CallOwnershipError(
                f"call {self.call.call_id} ({self.call.state}) is owned by '{owner}', denied for '{client_id}'"
            )

    @property
    def ec20(self) -> bool:
        return self.kind == "ec20"

    def _set_state(self, st: str) -> None:
        prev = self.call.state
        if st == prev:
            return
        self.call.state = st
        just_answered = False
        if st == "active" and self.call.answered_at is None:
            self.call.answered_at = time.time()
            just_answered = True
        if st == "active" and self.ec20:
            if self.recorder.enabled and self.call.call_id:
                try:
                    sess = self.recorder.start_call(
                        call_id=self.call.call_id,
                        number=self.call.number,
                        direction=self.call.direction,
                        owner_client_id=self.call.owner_client_id,
                        started_at=self.call.started_at,
                        answered_at=self.call.answered_at,
                    )
                    if sess is not None:
                        self.call.recording_id = sess.call_id
                        self.call.recording_path = str(sess.opus_path)
                        self.call.recording_url = sess.recording_url
                        if self.uac:
                            self.uac.set_recorder(sess)
                except Exception as e:
                    log.warning("failed to start call recording for %s: %s", self.call.call_id, e)
            threading.Thread(target=self._audio_on, daemon=True).start()
        if just_answered:
            self._call_cv.notify_all()
            threading.Thread(target=self.emit, args=("call_answered",),
                             kwargs={"call_id": self.call.call_id, "number": self.call.number,
                                     "direction": self.call.direction,
                                     "recording_id": self.call.recording_id,
                                     "recording_path": self.call.recording_path,
                                     "recording_url": self.call.recording_url}, daemon=True).start()
        self._call_cv.notify_all()

    def _end_call(self, reason: str, evidence: str | None = None) -> None:
        with self._call_cv:
            if (
                reason in ("hangup", "no_carrier")
                and self.call.call_id
                and self._hangup_requested_call_id == self.call.call_id
            ):
                reason = "local_hangup"
                evidence = f"local_hangup({evidence})" if evidence and evidence != "local_hangup" else "local_hangup"
            if self.call.state == "idle":
                return
            if self.call.state == "ended":
                cur_rank = _END_REASON_RANK.get(self.call.end_reason or "", 0)
                new_rank = _END_REASON_RANK.get(reason, 0)
                if new_rank > cur_rank:
                    self.call.end_reason = reason
                    self.call.end_evidence = evidence or reason
                    self._call_cv.notify_all()
                return
            self.call.state = "ended"
            self.call.ended_at = time.time()
            self.call.end_reason = reason
            self.call.end_evidence = evidence or reason
            self.call.lease_expires_at = None
            info = asdict(self.call)
            self._call_cv.notify_all()
        self._audio_done.set()
        self._rec_done.set()
        threading.Thread(target=self._audio_off_and_finalize, args=(info, reason), daemon=True).start()
        dur = round(info["ended_at"] - info["answered_at"], 1) if info["answered_at"] else 0
        threading.Thread(target=self.emit, args=("call_ended",),
                         kwargs={"call_id": info["call_id"], "number": info["number"], "direction": info["direction"],
                                 "owner_client_id": info.get("owner_client_id"),
                                 "recording_id": info.get("recording_id"),
                                 "recording_path": info.get("recording_path"),
                                 "recording_url": info.get("recording_url"),
                                 "reason": reason, "answered": info["answered_at"] is not None, "duration_s": dur},
                         daemon=True).start()

    # ================================================================== EC2x call audio + call polling
    def _pcmv(self, on: bool) -> None:
        try:
            self.modem.cmd("AT+QPCMV=1,2" if on else "AT+QPCMV=0", timeout=5)
            self._pcmv_on = on
        except ATError as e:
            log.warning("QPCMV %s failed: %s", on, e)

    def _audio_on(self) -> None:
        with self._audio_lock:
            if self.call.state != "active":
                return
            if not self._pcmv_on:
                self._pcmv(True)
            if self.uac:
                sess = self.recorder.active_session()
                if sess is not None and sess.call_id == self.call.call_id:
                    self.uac.set_recorder(sess)
                if not self.uac.running():
                    self.uac.start()

    def _audio_off_and_finalize(self, info: dict, reason: str) -> None:
        with self._audio_lock:
            try:
                if self.ec20:
                    self._audio_off_locked()
            finally:
                try:
                    if self.uac:
                        self.uac.set_recorder(None)
                except Exception:
                    pass
                try:
                    self.recorder.finish_call(
                        call_id=info.get("call_id"),
                        number=info.get("number"),
                        direction=info.get("direction"),
                        owner_client_id=info.get("owner_client_id"),
                        started_at=info.get("started_at"),
                        answered_at=info.get("answered_at"),
                        ended_at=info.get("ended_at"),
                        end_reason=reason,
                    )
                except Exception as e:
                    log.warning("recording finalize failed for %s: %s", info.get("call_id"), e)

    def _audio_off_locked(self) -> None:
        if self.uac:
            self.uac.stop()
        if self._pcmv_on:
            self._pcmv(False)

    def _audio_off(self) -> None:
        with self._audio_lock:
            self._audio_off_locked()

    def _clcc_poller(self) -> None:
        """EC2x reports no call-progress URCs (no VOICE CALL: BEGIN), so poll AT+CLCC while a call exists.
        The +CLCC lines are routed through _on_urc like the A76XX unsolicited ones."""
        misses = 0
        while True:
            time.sleep(0.5)
            if self.call.state not in ("idle", "ended") and self.call.lease_expires_at and time.time() > self.call.lease_expires_at:
                log.warning("call %s lease expired (owner=%s), auto-hanging up",
                            self.call.call_id, self.call.owner_client_id)
                try:
                    self.modem.cmd("AT+CHUP", timeout=10, check=False)
                except Exception:
                    pass
                self._end_call("lease_expired", evidence="lease_expired")
                misses = 0
                continue
            if not self.ec20 or self.call.state in ("idle", "ended") or not self.modem.connected.is_set():
                misses = 0
                continue
            try:
                p = self.modem.cmd("AT+CLCC", timeout=5, check=False, expect=("+CLCC:",))
            except ATError:
                continue
            voice = [l for l in p.lines if re.match(r"^\+CLCC: ?\d+,\d,\d,0,", l)]
            if voice or p.final != "OK":
                misses = 0
                continue
            misses += 1
            if misses >= 2 and time.time() - (self.call.started_at or 0) > 3:
                self._end_call("hangup", evidence="clcc:missing")
                misses = 0

    # ================================================================== guards
    def _check_number(self, number: str) -> str:
        n = re.sub(r"[\s\-()]", "", number)
        if not re.fullmatch(r"\+?\d{3,20}", n):
            raise ValueError(f"invalid phone number: {number!r}")
        if self.allowed and n not in self.allowed and n.removeprefix("+86") not in self.allowed:
            raise PermissionError(f"{n} is not in ALLOWED_NUMBERS")
        return n

    def _check_rate(self, kind: str, limit: int, client_id: str | None = None, client_limit: int | None = None) -> None:
        since = time.time() - 3600
        rows = self._exec("SELECT COUNT(*) AS n FROM usage WHERE kind=? AND ts>?", (kind, since))
        if rows[0]["n"] >= limit:
            raise PermissionError(f"global rate limit: at most {limit} {kind} per hour")
        if client_id and client_limit is not None and client_limit > 0:
            crows = self._exec("SELECT COUNT(*) AS n FROM usage WHERE kind=? AND client_id=? AND ts>?",
                               (kind, client_id, since))
            if crows[0]["n"] >= client_limit:
                raise PermissionError(f"client '{client_id}' rate limit: at most {client_limit} {kind} per hour")

    def _count(self, kind: str, number: str, client_id: str = "") -> None:
        self._exec("INSERT INTO usage(ts,kind,number,client_id) VALUES(?,?,?,?)", (time.time(), kind, number, client_id or ""))

    # ================================================================== SMS
    def send_sms(self, number: str, text: str, client_id: str = "hermes", max_per_hour: int | None = None) -> dict:
        n = self._check_number(number)
        if not text:
            raise ValueError("empty text")
        self._check_rate("sms", self.max_sms_h, client_id=client_id, client_limit=max_per_hour)
        dest = "+86" + n if re.fullmatch(r"1\d{10}", n) else n   # China Telecom delivers reliably in intl format
        pdus = encodeSmsSubmitPdu(dest, text, requestStatusReport=False)
        refs = []
        for pdu in pdus:
            p = self.modem.cmd(f"AT+CMGS={pdu.tpduLength}", timeout=60, expect=("+CMGS:",),
                               data=str(pdu).encode() + b"\x1a", data_delay=0)
            refs += [l.split(":", 1)[1].strip() for l in p.lines if l.startswith("+CMGS:")]
        self._count("sms", n, client_id=client_id)
        self._exec("INSERT INTO sms(direction,number,text,ts,status,client_id) VALUES('out',?,?,?,'sent',?)",
                   (n, text, time.time(), client_id))
        self.emit("sms_sent", number=n, parts=len(pdus), client_id=client_id)
        return {"ok": True, "number": n, "parts": len(pdus), "refs": refs, "client_id": client_id}

    def list_sms(self, direction: str | None = None, since_id: int = 0, limit: int = 50) -> list[dict]:
        q, args = "SELECT * FROM sms WHERE id>?", [since_id]
        if direction in ("in", "out"):
            q += " AND direction=?"
            args.append(direction)
        q += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        return [dict(r) for r in self._exec(q, tuple(args))]

    def _sms_worker(self) -> None:
        while True:
            with self._sms_cv:
                while not self._sms_jobs:
                    self._sms_cv.wait()
                idx = self._sms_jobs.pop(0)
            try:
                p = self.modem.cmd(f"AT+CMGR={idx}", timeout=15, expect=("+CMGR:", ""))
                pdu = next((l for l in p.lines if re.fullmatch(r"[0-9A-Fa-f]{20,}", l)), None)
                if pdu:
                    self._store_incoming_pdu(pdu)
                self.modem.cmd(f"AT+CMGD={idx}", timeout=10, check=False)
            except Exception as e:
                log.error("reading SMS %s failed: %s", idx, e)

    def _store_incoming_pdu(self, pdu_hex: str) -> None:
        try:
            d = decodeSmsPdu(pdu_hex)
        except Exception as e:
            log.error("cannot decode PDU: %s (%s)", e, pdu_hex[:40])
            return
        if d.get("type") != "SMS-DELIVER":
            self.emit("sms_other", pdu_type=d.get("type"))
            return
        number, text = d.get("number"), d.get("text") or ""
        sent = str(d.get("time")) if d.get("time") else None
        concat = next((u for u in (d.get("udh") or []) if isinstance(u, Concatenation)), None)
        if concat and concat.parts > 1:
            self._exec("INSERT OR REPLACE INTO sms_parts VALUES(?,?,?,?,?,?,?)",
                       (concat.reference, number, concat.parts, concat.number, text, sent, time.time()))
            rows = self._exec("SELECT * FROM sms_parts WHERE ref=? AND number=? ORDER BY seq", (concat.reference, number))
            if len(rows) < concat.parts:
                return
            text = "".join(r["text"] for r in rows)
            sent = rows[0]["sent_ts"]
            self._exec("DELETE FROM sms_parts WHERE ref=? AND number=?", (concat.reference, number))
        code = extract_verification_code(text)
        rows = self._exec("INSERT INTO sms(direction,number,text,ts,sent_ts,status,verification_code) VALUES('in',?,?,?,?,'received',?) RETURNING id",
                          (number, text, time.time(), sent, code or ""))
        self.emit("sms_received", sms_id=rows[0]["id"], number=number, text=text, sent_at=sent, verification_code=code)

    # ================================================================== calls
    def dial(self, number: str, wait_answer_s: float = 45, client_id: str = "hermes",
             priority: str = "normal", max_per_hour: int | None = None,
             preload_text: str = "") -> dict:
        n = self._check_number(number)
        self._check_rate("call", self.max_calls_h, client_id=client_id, client_limit=max_per_hour)
        with self._call_cv:
            if self.call.state not in ("idle", "ended"):
                raise CallConflictError(
                    f"line busy: call is {self.call.state} (owner={self.call.owner_client_id})"
                )
            self._new_call("out", n, "dialing", owner_client_id=client_id, priority=priority)
            cid = self.call.call_id
        self._count("call", n, client_id=client_id)
        try:
            if self.ec20:
                self._pcmv(True)          # route call audio to USB before the call (Quectel UAC note)
            self.modem.cmd(f"ATD{n};", timeout=20, finals=("NO CARRIER", "BUSY", "NO ANSWER", "NO DIALTONE"))
        except Exception:
            self._end_call("dial_error", evidence="dial_error")
            raise
        if preload_text and preload_text.strip():
            clean_preload = preload_text.strip()
            with self._call_cv:
                if self.call.call_id == cid:
                    self._call_preload_text = clean_preload
                    self._call_preload_call_id = cid
            try:
                pr = self.preload_tts(clean_preload, wait=False)
                log.info("dial ring-time preload started (call_id=%s, source=%s)", cid, pr.get("source"))
            except Exception as e:
                log.warning("dial ring-time preload failed: %s", e)
        self.emit("call_dialing", call_id=cid, number=n, client_id=client_id)
        return self.wait_call(("active", "ended"), wait_answer_s)

    def wait_call(self, states: tuple[str, ...], timeout: float) -> dict:
        deadline = time.time() + timeout
        with self._call_cv:
            while self.call.state not in states:
                left = deadline - time.time()
                if left <= 0:
                    break
                self._call_cv.wait(timeout=min(left, 1))
            return asdict(self.call)

    def answer(self, client_id: str = "hermes", preload_text: str = "") -> dict:
        with self._call_cv:
            if self.call.state not in ("incoming", "waiting"):
                raise RuntimeError(f"no incoming call (state={self.call.state})")
            self.call.owner_client_id = client_id or "hermes"
            self.call.lease_expires_at = time.time() + self.call_lease_ttl
        if preload_text and preload_text.strip():
            clean_preload = preload_text.strip()
            with self._call_cv:
                if self.call.state in ("incoming", "waiting", "active"):
                    self._call_preload_text = clean_preload
                    self._call_preload_call_id = self.call.call_id
            try:
                self.preload_tts(clean_preload, wait=False)
            except Exception as e:
                log.warning("answer preload failed: %s", e)
        if self.ec20:
            self._pcmv(True)
        self.modem.cmd("ATA", timeout=15, check=False)
        return self.wait_call(("active", "ended"), 10)

    def hangup(self, client_id: str | None = None, is_admin: bool = True) -> dict:
        with self._call_cv:
            if self.call.state in ("idle", "ended"):
                return asdict(self.call)
        self.require_call_owner(client_id, is_admin=is_admin, allow_admin_override=True)
        with self._call_cv:
            if self.call.state not in ("idle", "ended") and self.call.call_id:
                self._hangup_requested_call_id = self.call.call_id
        self.modem.cmd("AT+CHUP", timeout=10, check=False)   # vendor note: use AT+CHUP, not ATH
        st = self.wait_call(("ended", "idle"), 5)
        if st["state"] not in ("ended", "idle"):
            self._end_call("local_hangup", evidence="local_hangup")
        return asdict(self.call)

    def _require_active(self) -> None:
        if self.call.state != "active":
            raise RuntimeError(f"no active call (state={self.call.state})")

    def send_dtmf(self, keys: str, client_id: str | None = None, is_admin: bool = False) -> dict:
        self._require_active()
        self.require_call_owner(client_id, is_admin=is_admin)
        if not re.fullmatch(r"[0-9*#A-D]{1,20}", keys):
            raise ValueError("DTMF keys must be 0-9 * # A-D, max 20")
        self.modem.cmd(f'AT+VTS="{keys}"', timeout=10 + len(keys))
        return {"ok": True}

    # ---------------------------------------------------------------- speaking
    def _is_volc_tts(self) -> bool:
        return self.tts_engine == "volc" and bool(self.volc_key)

    def _is_minimax_tts(self) -> bool:
        return (not self._is_volc_tts()) and ("t2a_v2" in self.tts_url)

    def _tts_cache_identity(self) -> tuple[str, str, str]:
        if self._is_volc_tts():
            return ("volc", self.volc_resource, self.volc_voice)
        if self._is_minimax_tts():
            return ("minimax", self.tts_model, self.tts_voice)
        return ("openai", self.tts_model, self.tts_voice)

    def _synth_pcm8k(self, text: str) -> bytes:
        audio = self._nas_tts(text)
        return to_pcm8k(audio)

    def preload_tts(self, text: str, wait: bool = False) -> dict:
        """Async pre-synthesize and pre-transcode `text` to 8 kHz s16le mono PCM (memory + /data/tts_cache/)."""
        if not (self._is_volc_tts() or self.tts_url):
            raise RuntimeError("TTS not configured")
        return self.tts_cache.preload(text, wait=wait)

    def say_ec20(self, text: str, interrupt=None) -> dict:
        """EC2x unified low-latency speech: memory/disk/inflight PCM cache first, else stream/pipeline or synth+cache."""
        self._require_active()
        pcm, src = self.tts_cache.get(text)
        if pcm is not None:
            r = self.play_pcm(pcm, interrupt=interrupt)
            r["tts_cache"] = src
            return r
        if self._is_minimax_tts():
            r = self.say_stream(text, interrupt=interrupt)
            r.setdefault("tts_cache", "stream")
            return r
        if len(_split_tts_chunks(text)) > 1:
            return self.say_pipelined(text, interrupt=interrupt)
        pcm, src = self.tts_cache.get_or_synthesize(text)
        r = self.play_pcm(pcm, interrupt=interrupt)
        r["tts_cache"] = src
        return r

    def say_pipelined(self, text: str, interrupt=None) -> dict:
        """EC2x: sentence-pipelined TTS + playback via uac.play_stream for low first-audio latency and zero gaps."""
        self._require_active()
        if not self.uac:
            raise RuntimeError("no UAC sound card")
        chunks = _split_tts_chunks(text)
        if len(chunks) <= 1:
            pcm, src = self.tts_cache.get_or_synthesize(text)
            r = self.play_pcm(pcm, interrupt=interrupt)
            r["tts_cache"] = src
            return r
        self._audio_on()
        ended = lambda: self.call.state != "active" or (interrupt is not None and interrupt())
        collected = bytearray()
        pool = ThreadPoolExecutor(max_workers=min(3, len(chunks)), thread_name_prefix="tts-pipe")
        futs = [pool.submit(self.tts_cache.get_or_synthesize, c) for c in chunks]

        def _iter_pcm():
            try:
                for fut in futs:
                    while not fut.done():
                        if ended():
                            return
                        time.sleep(0.02)
                    if ended():
                        return
                    pcm, _src = fut.result()
                    if pcm:
                        collected.extend(pcm)
                        yield pcm
            finally:
                for f in futs:
                    f.cancel()
                pool.shutdown(wait=False, cancel_futures=True)

        r = self.uac.play_stream(_iter_pcm(), interrupt=ended)
        if collected and not r.get("interrupted") and not r.get("stream_error"):
            try:
                self.tts_cache.put(text, bytes(collected))
            except Exception as e:
                log.warning("tts_cache put after pipeline failed: %s", e)
        r.update(engine="uac-pipeline", chunks=len(chunks), tts_cache="pipeline", ok=self.call.state == "active")
        if r.get("ok") or r.get("audio_s"):
            self._call_has_spoken = True
        return r

    def say(self, text: str, engine: str = "auto", client_id: str | None = None, is_admin: bool = False) -> dict:
        """Speak text into the call. engine: module (built-in TTS) | nas (TTS_URL) | auto."""
        self._require_active()
        self.require_call_owner(client_id, is_admin=is_admin)
        has_nas_tts = bool(self.tts_url) or self._is_volc_tts()
        if engine == "nas" or (engine == "auto" and has_nas_tts):
            if not has_nas_tts:
                raise RuntimeError("TTS_URL not configured")
            if self.ec20:
                r = self.say_ec20(text)
            else:
                audio = self._nas_tts(text)
                r = self.play_audio_bytes(audio)
            if r.get("ok"):
                self.recorder.append_transcript(self.call.call_id, "assistant", text)
            return r
        if self.ec20:
            raise RuntimeError("EC2x has no Chinese built-in TTS here; configure TTS_URL")
        self.modem.cmd("AT+CDTAM=1", timeout=5)
        for chunk in _split_text(text, 120):
            self._audio_done.clear()
            hexs = chunk.encode("utf-16-be").hex().upper()
            self.modem.cmd(f'AT+CTTS=1,"{hexs}"', timeout=10, expect=("+CTTS:",))
            if not self._audio_done.wait(timeout=10 + len(chunk) * 0.5):
                log.warning("TTS end not reported")
            if self.call.state != "active":
                return {"ok": False, "reason": "call ended while speaking"}
        self._call_has_spoken = True
        return {"ok": True, "engine": "module"}

    def _volc_tts(self, text: str) -> bytes:
        """Volcengine doubao TTS 2.0 (seed-tts-2.0): chunked JSON, base64 audio."""
        import uuid as _uuid
        body = json.dumps({
            "user": {"uid": "nas-phone"},
            "req_params": {
                "text": text,
                "speaker": self.volc_voice,
                "audio_params": {"format": "wav", "sample_rate": 8000},
            },
        }).encode()
        import httpkeep
        raw = httpkeep.post(self.volc_url, body, {
            "Content-Type": "application/json",
            "X-Api-Key": self.volc_key,
            "X-Api-Request-Id": str(_uuid.uuid4()),
            "X-Api-Resource-Id": self.volc_resource,
        })
        out = []
        for line in raw.split(b"\n"):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            code = obj.get("code")
            if code not in (0, None, 20000000):
                raise RuntimeError("Volc TTS error %s: %s" % (code, obj.get("message")))
            d = obj.get("data")
            if d:
                out.append(base64.b64decode(d))
        if not out:
            raise RuntimeError("Volc TTS returned no audio")
        return b"".join(out)

    def _nas_tts(self, text: str) -> bytes:
        if self.tts_engine == "volc" and self.volc_key:
            return self._volc_tts(text)
        if "t2a_v2" in self.tts_url:  # MiniMax (api.minimaxi.com/v1/t2a_v2): JSON reply with hex audio
            body = json.dumps({"model": self.tts_model, "text": text, "stream": False,
                               "voice_setting": {"voice_id": self.tts_voice, "speed": 1.0, "vol": 1.0, "pitch": 0},
                               "audio_setting": {"format": "mp3", "sample_rate": 16000, "bitrate": 64000, "channel": 1}},
                              ensure_ascii=False).encode()
            req = urllib.request.Request(self.tts_url, data=body, method="POST")
            req.add_header("Content-Type", "application/json")
            req.add_header("Authorization", f"Bearer {self.tts_key}")
            res = json.loads(urllib.request.urlopen(req, timeout=60).read())
            br = res.get("base_resp") or {}
            if br.get("status_code", 0) != 0:
                raise RuntimeError(f"MiniMax TTS error {br.get('status_code')}: {br.get('status_msg')}")
            return bytes.fromhex((res.get("data") or {}).get("audio", ""))
        body = json.dumps({"model": self.tts_model, "voice": self.tts_voice, "input": text, "response_format": "wav"}).encode()
        req = urllib.request.Request(self.tts_url, data=body, method="POST")
        req.add_header("Content-Type", "application/json")
        if self.tts_key:
            req.add_header("Authorization", f"Bearer {self.tts_key}")
        return urllib.request.urlopen(req, timeout=60).read()

    def _tts_stream(self, text: str):
        """MiniMax t2a_v2 streaming: yields raw 8 kHz s16 mono PCM as it is synthesised."""
        body = json.dumps({"model": self.tts_model, "text": text, "stream": True,
                           "voice_setting": {"voice_id": self.tts_voice, "speed": 1.0, "vol": 1.0, "pitch": 0},
                           "audio_setting": {"format": "pcm", "sample_rate": 8000, "channel": 1}},
                          ensure_ascii=False).encode()
        import httpkeep
        lines = httpkeep.post_lines(self.tts_url, body, {"Content-Type": "application/json",
                                                         "Authorization": f"Bearer {self.tts_key}"})
        try:
            for line in lines:
                line = line.strip()
                if not line.startswith(b"data:"):
                    continue
                d = json.loads(line[5:])
                br = d.get("base_resp") or {}
                if br.get("status_code", 0) != 0:
                    raise RuntimeError(f"MiniMax TTS error {br.get('status_code')}: {br.get('status_msg')}")
                data = d.get("data") or {}
                if data.get("status") == 1 and data.get("audio"):   # status 2 repeats the whole clip
                    yield bytes.fromhex(data["audio"])
        finally:
            lines.close()

    def say_stream(self, text: str, interrupt=None) -> dict:
        """EC2x: speak while synthesising (first sound ~0.3 s after the request), caching clean completions."""
        self._require_active()
        if not self.uac:
            raise RuntimeError("no UAC sound card")
        self._audio_on()
        ended = lambda: self.call.state != "active" or (interrupt is not None and interrupt())
        collected = bytearray()

        def _tee():
            gen = self._tts_stream(text)
            try:
                for chunk in gen:
                    collected.extend(chunk)
                    yield chunk
            finally:
                gen.close()

        r = self.uac.play_stream(_tee(), interrupt=ended)
        if r.get("stream_error") and not r.get("audio_s"):     # nothing came through: non-streaming fallback
            log.warning("streaming TTS gave no audio, falling back")
            pcm, src = self.tts_cache.get_or_synthesize(text)
            fb = self.play_pcm(pcm, interrupt=interrupt)
            fb["tts_cache"] = src
            return fb
        if collected and not r.get("interrupted") and not r.get("stream_error"):
            try:
                self.tts_cache.put(text, bytes(collected))
            except Exception as e:
                log.warning("tts_cache put after stream failed: %s", e)
        r.update(engine="uac-stream", ok=self.call.state == "active")
        if r.get("ok") or r.get("audio_s"):
            self._call_has_spoken = True
        return r

    def play_audio_bytes(self, audio: bytes, interrupt=None, client_id: str | None = None, is_admin: bool = False) -> dict:
        self._require_active()
        self.require_call_owner(client_id, is_admin=is_admin)
        if self.ec20:
            return self.play_pcm(to_pcm8k(audio), interrupt=interrupt)
        fmts = [PLAY_FORMAT] + [f for f in ("mp3", "wav") if f != PLAY_FORMAT]
        last = None
        for fmt in fmts:
            data = _transcode(audio, fmt)
            if len(data) > MAX_UPLOAD_BYTES:
                last = ValueError(f"audio too long ({len(data)} bytes {fmt}, max {MAX_UPLOAD_BYTES}); split it")
                continue
            path = f"{MODULE_PLAY_BASE}.{fmt}"
            try:
                self._module_delete(path)
                self.modem.cmd(f'AT+CFTRANRX="{path}",{len(data)}', timeout=60, data=data, data_chunk=512, data_delay=0.02)
                self._audio_done.clear()
                self.modem.cmd(f'AT+CCMXPLAY="{path}",1,0', timeout=10, expect=("+CCMXPLAY:",))
            except ATError as e:
                log.warning("play as %s failed: %s", fmt, e)
                last = e
                continue
            secs = _duration(audio) + 10
            if not self._audio_done.wait(timeout=secs):
                self.modem.cmd("AT+CCMXSTOP", timeout=5, check=False)
            if self.call.state == "active":
                self._call_has_spoken = True
            return {"ok": self.call.state == "active", "engine": "file", "format": fmt}
        raise last or RuntimeError("playback failed")

    def play_pcm(self, pcm: bytes, wait: bool = True, interrupt=None) -> dict:
        """EC2x: raw 8 kHz s16 mono straight into the call."""
        self._require_active()
        if not self.uac:
            raise RuntimeError("no UAC sound card")
        self._audio_on()
        ended = lambda: self.call.state != "active" or (interrupt is not None and interrupt())
        r = self.uac.play(pcm, wait=wait, interrupt=ended if wait else None)
        r.update(engine="uac", ok=self.call.state == "active")
        if r.get("ok") or r.get("audio_s"):
            self._call_has_spoken = True
        return r

    def stop_audio(self) -> dict:
        if self.ec20:
            if self.uac:
                self.uac.stop_play()
            return {"ok": True}
        self.modem.cmd("AT+CCMXSTOP", timeout=5, check=False)
        self.modem.cmd("AT+CTTS=0", timeout=5, check=False)
        return {"ok": True}

    # ---------------------------------------------------------------- listening
    def listen(self, seconds: float = 8, transcribe: bool = True, client_id: str | None = None, is_admin: bool = False) -> dict:
        """Record what the other party says for `seconds`, pull the WAV back, optionally transcribe."""
        self._require_active()
        self.require_call_owner(client_id, is_admin=is_admin)
        seconds = max(1.0, min(float(seconds), MAX_LISTEN_SECONDS))
        if self.ec20:
            self._audio_on()
            start = self.uac.pos()
            end = time.time() + seconds
            while time.time() < end and self.call.state == "active":
                time.sleep(0.05)
            from talk import pcm_wav
            return self._finish_listen(pcm_wav(self.uac.read(start)), transcribe)
        self._module_delete(MODULE_REC_FILE)
        self._rec_done.clear()
        self.modem.cmd(f'AT+CREC=2,"{MODULE_REC_FILE}"', timeout=10, expect=("+CREC:",))
        self._rec_done.wait(timeout=seconds)   # returns early if file full or call ends
        self.modem.cmd("AT+CREC=0", timeout=10, check=False, expect=("+CREC:",))
        time.sleep(0.3)
        p = self.modem.cmd(f'AT+CFTRANTX="{MODULE_REC_FILE}"', timeout=120, expect=("+CFTRANTX:",))
        wav = bytes(p.binary)
        self._module_delete(MODULE_REC_FILE)
        return self._finish_listen(wav, transcribe)

    def _finish_listen(self, wav: bytes, transcribe: bool) -> dict:
        name = f"{time.strftime('%Y%m%d-%H%M%S')}-{self.call.call_id or 'x'}.wav"
        (self.data / "recordings" / name).write_bytes(wav)
        out = {"ok": True, "recording": name, "bytes": len(wav), "call_state": self.call.state}
        if transcribe and (self._is_volc_asr() or self.asr_url or self.asr_local) and wav:
            try:
                t0 = time.time()
                out["text"] = self.transcribe_bytes(wav)
                out["asr_seconds"] = round(time.time() - t0, 2)
                if out["text"]:
                    self.recorder.append_transcript(self.call.call_id, "caller", out["text"])
            except Exception as e:
                out["asr_error"] = str(e)
        return out

    def _asr_local(self, wav: bytes) -> str:
        """Local ASR on CPU. ASR_LOCAL_MODEL = a SenseVoice dir (model.int8.onnx + tokens.txt, via sherpa-onnx,
        ~0.1 s per utterance) or a faster-whisper model (~1.4 s: whisper always encodes a 30 s window)."""
        with self._whisper_lock:
            sv = Path(self.asr_local) / "tokens.txt"
            if sv.exists():
                return self._asr_sensevoice(wav)
            if self._whisper is None:
                from faster_whisper import WhisperModel
                self._whisper = WhisperModel(self.asr_local, device="cpu", compute_type="int8",
                                             download_root=str(self.data / "models"),
                                             cpu_threads=env_int("ASR_THREADS", 6))
                log.info("whisper model %s loaded", self.asr_local)
            # decode with ffmpeg ourselves (faster-whisper's PyAV path breaks with newer av releases)
            import numpy as np
            pcm = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0",
                                  "-f", "s16le", "-ac", "1", "-ar", "16000", "pipe:1"],
                                 input=wav, capture_output=True, check=True, timeout=60).stdout
            audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
            segs, _info = self._whisper.transcribe(
                audio, language=self.asr_lang or None, beam_size=1, vad_filter=True,
                initial_prompt="以下是普通话电话录音的简体中文转写。")
            return "".join(s.text for s in segs).strip()

    def _asr_sensevoice(self, wav: bytes) -> str:
        import numpy as np
        if self._whisper is None:
            import sherpa_onnx
            d = Path(self.asr_local)
            model = d / "model.int8.onnx"
            if not model.exists():
                model = d / "model.onnx"
            self._whisper = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=str(model), tokens=str(d / "tokens.txt"), num_threads=env_int("ASR_THREADS", 6),
                language=self.asr_lang or "auto", use_itn=True)
            log.info("SenseVoice model %s loaded", model)
        pcm = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0",
                              "-f", "s16le", "-ac", "1", "-ar", "16000", "pipe:1"],
                             input=wav, capture_output=True, check=True, timeout=60).stdout
        audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        s = self._whisper.create_stream()
        s.accept_waveform(16000, audio)
        self._whisper.decode_stream(s)
        return s.result.text.strip()

    def _is_volc_asr(self) -> bool:
        return self.asr_engine == "volc" and bool(self.volc_key)

    def _volc_asr(self, audio: bytes) -> str:
        """Volcengine Seed ASR 2.0 flash recognition (openspeech v3, TLS keep-alive)."""
        import httpkeep
        if audio[:4] == b"RIFF":
            fmt, payload = "wav", audio
        elif audio[:3] == b"ID3" or audio[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
            fmt, payload = "mp3", audio
        elif audio[:4] == b"OggS":
            fmt, payload = "ogg", audio
        else:
            payload = subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0",
                 "-f", "wav", "-ac", "1", "-ar", "16000", "pipe:1"],
                input=audio, capture_output=True, check=True, timeout=30,
            ).stdout
            fmt = "wav"
        body = json.dumps({
            "user": {"uid": "nas-phone"},
            "audio": {"data": base64.b64encode(payload).decode("ascii"), "format": fmt},
            "request": {"model_name": "bigmodel", "enable_itn": True, "enable_punc": True},
        }).encode()
        raw = httpkeep.post(self.volc_asr_url, body, {
            "Content-Type": "application/json",
            "X-Api-Key": self.volc_key,
            "X-Api-Resource-Id": self.volc_asr_resource,
            "X-Api-Request-Id": str(uuid.uuid4()),
            "X-Api-Sequence": "-1",
        })
        res = json.loads(raw.decode("utf-8", errors="replace"))
        hdr = res.get("header") or {}
        code = hdr.get("code")
        if code == 20000003:   # silent audio
            return ""
        if code not in (None, 0, 20000000):
            raise RuntimeError(f"Volc ASR error {code}: {hdr.get('message')}")
        return ((res.get("result") or {}).get("text") or "").strip()

    def transcribe_bytes(self, audio: bytes) -> str:
        """Any audio format -> text (Volcengine ASR if enabled, with local/remote fallback)."""
        if self._is_volc_asr():
            try:
                return self._volc_asr(audio)
            except Exception as e:
                if self.asr_local:
                    log.warning("Volc ASR failed (%s), falling back to local ASR", e)
                    return self._asr_local(audio)
                raise
        if self.asr_local:
            return self._asr_local(audio)
        if self.asr_url:
            return self._asr(audio)
        raise RuntimeError("no ASR configured")

    def warm_asr(self) -> None:
        if self.asr_local:
            try:
                self._asr_local(_silence_wav(1))
            except Exception as e:
                log.warning("ASR warm-up failed: %s", e)

    def _asr(self, wav: bytes) -> str:
        boundary = uuid.uuid4().hex
        parts = []
        for k, v in (("model", self.asr_model), ("language", self.asr_lang), ("response_format", "json")):
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="a.wav"\r\n'
                     f"Content-Type: audio/wav\r\n\r\n".encode() + wav + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        req = urllib.request.Request(self.asr_url, data=b"".join(parts), method="POST")
        req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
        if self.asr_key:
            req.add_header("Authorization", f"Bearer {self.asr_key}")
        res = json.loads(urllib.request.urlopen(req, timeout=120).read())
        return res.get("text", "").strip()

    def _module_delete(self, path: str) -> None:
        drive, name = path.split("/", 1)
        self.modem.cmd(f"AT+FSCD={drive.upper()}", timeout=5, check=False)
        self.modem.cmd(f"AT+FSDEL={name}", timeout=5, check=False)


def _silence_wav(seconds: int) -> bytes:
    import io
    import wave
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"\x00\x00" * 8000 * seconds)
    return buf.getvalue()


def _split_text(text: str, n: int) -> list[str]:
    parts, cur = [], ""
    for piece in re.split(r"(?<=[。！？!?；;，,\n])", text):
        if len(cur) + len(piece) > n and cur:
            parts.append(cur)
            cur = ""
        while len(piece) > n:
            parts.append(piece[:n])
            piece = piece[n:]
        cur += piece
    if cur.strip():
        parts.append(cur)
    return parts


def _split_tts_chunks(text: str, first_max: int = 35, next_max: int = 90) -> list[str]:
    """Split text on sentence/clause boundaries: short first chunk for fast TTFA, larger later chunks."""
    parts, cur = [], ""
    limit = first_max
    for piece in re.split(r"(?<=[。！？!?；;，,\n])", text or ""):
        if not piece:
            continue
        if len(cur) + len(piece) > limit and cur.strip():
            parts.append(cur.strip())
            cur = ""
            limit = next_max
        while len(piece) > limit:
            if cur.strip():
                parts.append(cur.strip())
                cur = ""
                limit = next_max
            parts.append(piece[:limit].strip())
            piece = piece[limit:]
            limit = next_max
        cur += piece
    if cur.strip():
        parts.append(cur.strip())
    return [p for p in parts if p]


_CODECS = {
    "mp3": ["-ar", "8000", "-ac", "1", "-c:a", "libmp3lame", "-b:a", "16k"],
    "wav": ["-ar", "8000", "-ac", "1", "-c:a", "pcm_s16le"],
    "amr": ["-ar", "8000", "-ac", "1", "-c:a", "libopencore_amrnb", "-b:a", "12.2k"],
}


_VOICE_CLARITY_AF = (
    "highpass=f=100,lowpass=f=3700,"
    "acompressor=threshold=-18dB:ratio=2.5:attack=10:release=100,"
    "alimiter=limit=0.95"
)


def _transcode(audio: bytes, fmt: str) -> bytes:
    """Any audio -> 8kHz mono file the module can play into a call."""
    with tempfile.TemporaryDirectory() as d:
        src, dst = Path(d) / "in", Path(d) / f"out.{fmt}"
        src.write_bytes(audio)
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", str(src),
                        "-af", _VOICE_CLARITY_AF, *_CODECS[fmt], str(dst)],
                       check=True, timeout=60)
        return dst.read_bytes()


def to_pcm8k(audio: bytes) -> bytes:
    """Any audio -> raw 8 kHz / s16le / mono (what the EC2x UAC endpoint takes)."""
    return subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0",
                           "-af", _VOICE_CLARITY_AF,
                           "-f", "s16le", "-ac", "1", "-ar", str(UAC_RATE), "pipe:1"],
                          input=audio, capture_output=True, check=True, timeout=60).stdout


def _duration(audio: bytes) -> float:
    with tempfile.NamedTemporaryFile() as f:
        f.write(audio)
        f.flush()
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", f.name],
                           capture_output=True, text=True, timeout=30)
    try:
        return float(r.stdout.strip())
    except ValueError:
        return 60.0
