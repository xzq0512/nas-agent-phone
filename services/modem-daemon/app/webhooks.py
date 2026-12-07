"""Persistent SQLite-backed webhook delivery queue with anti-replay HMAC signing and strict no-redirect.

Design goals (modem-daemon v2.1):
1. Durability: every webhook delivery is persisted in `webhook_deliveries` before network I/O,
   so container restarts or transient receiver outages (e.g. Hermes gateway restart) never drop events.
2. No secrets in DB: rows store `target_key` (e.g. 'primary', 'task', 'sub:<id>') and resolve live
   token/secret at send time, so secret rotation immediately rescues queued retries.
3. Anti-replay signing: signs `f'{timestamp}.{body}'` with HMAC-SHA256 using a fresh timestamp on
   every attempt, sending both `X-Webhook-Signature-V2` (Hermes-compatible raw hex) and
   `X-Webhook-Signature` (`sha256=<hex>`), plus stable `X-Webhook-Delivery-Id` for idempotency.
4. Strict no-redirect: `allow_redirects=False`; any 3xx response is blocked and treated as a failure
   so signed headers and Bearer tokens can never leak to an unregistered redirect target.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import threading
import time
from typing import Any, Callable

import requests

log = logging.getLogger("webhooks")

DEFAULT_BACKOFF_S: tuple[int, ...] = (60, 300, 900, 3600, 21600)   # 1m, 5m, 15m, 1h, 6h
DEFAULT_CONNECT_TIMEOUT_S = 5.0
DEFAULT_READ_TIMEOUT_S = 10.0
DEFAULT_MAX_SKEW_S = 300


def canonical_body(payload: dict[str, Any]) -> bytes:
    """Serialize payload once to deterministic UTF-8 JSON bytes (signed and sent identically)."""
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def sign_payload(secret: str, timestamp: int, body: bytes) -> tuple[str, str]:
    """Compute anti-replay HMAC-SHA256 over `{timestamp}.{body}`.

    Returns `(raw_hex, prefixed_sig)` where `raw_hex` matches Hermes `X-Webhook-Signature-V2`
    and `prefixed_sig` (`sha256=<hex>`) matches standard `X-Webhook-Signature`.
    """
    signed = f"{int(timestamp)}.".encode("ascii") + body
    digest = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    return digest, f"sha256={digest}"


def verify_signature(
    secret: str,
    timestamp: str | int,
    signature: str,
    body: bytes,
    *,
    max_skew_s: int = DEFAULT_MAX_SKEW_S,
    now: float | None = None,
) -> bool:
    """Verify an incoming webhook signature with anti-replay timestamp window check."""
    if not secret or not signature:
        return False
    try:
        ts = int(timestamp)
    except (TypeError, ValueError):
        return False
    cur = time.time() if now is None else float(now)
    if abs(cur - ts) > max_skew_s:
        return False
    raw_hex, prefixed = sign_payload(secret, ts, body)
    sig = signature.strip()
    if sig.startswith("sha256="):
        return hmac.compare_digest(sig, prefixed)
    return hmac.compare_digest(sig, raw_hex)


def default_http_sender(
    url: str,
    body: bytes,
    headers: dict[str, str],
    timeout: tuple[float, float] = (DEFAULT_CONNECT_TIMEOUT_S, DEFAULT_READ_TIMEOUT_S),
) -> tuple[int, str]:
    """POST body with redirects strictly disabled. Returns `(status_code, detail)`."""
    resp = requests.post(url, data=body, headers=headers, timeout=timeout, allow_redirects=False)
    if 300 <= resp.status_code < 400:
        loc = resp.headers.get("Location", "")
        return resp.status_code, f"redirect blocked: HTTP {resp.status_code} ({loc[:120]})"
    if resp.status_code < 200 or resp.status_code >= 300:
        snippet = (resp.text or "")[:160].replace("\n", " ")
        return resp.status_code, f"HTTP {resp.status_code}: {snippet}"
    return resp.status_code, "ok"


class WebhookQueue:
    """SQLite-backed durable webhook delivery queue with atomic claim and exponential backoff."""

    def __init__(
        self,
        conn_factory: Callable[[], Any],
        db_lock: threading.Lock,
        target_resolver: Callable[[str, str], tuple[str, str, str]],
        *,
        backoff_s: tuple[int, ...] = DEFAULT_BACKOFF_S,
        sender: Callable[[str, bytes, dict[str, str], tuple[float, float]], tuple[int, str]] | None = None,
        poll_interval_s: float = 2.0,
    ):
        self._conn_factory = conn_factory
        self._db_lock = db_lock
        self._resolve = target_resolver
        self._backoff = tuple(backoff_s)
        self._max_attempts = len(self._backoff) + 1
        self._sender = sender or default_http_sender
        self._poll_interval_s = max(0.05, float(poll_interval_s))
        self._cv = threading.Condition()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._init_schema()

    def _init_schema(self) -> None:
        with self._db_lock, self._conn_factory() as c:
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS webhook_deliveries(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    next_attempt_at REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    event_type TEXT NOT NULL,
                    target_key TEXT NOT NULL,
                    url TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 6,
                    last_status_code INTEGER DEFAULT NULL,
                    last_error TEXT DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_wh_due ON webhook_deliveries(status, next_attempt_at);
                """
            )
            c.commit()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self.recover_stale()
        self._thread = threading.Thread(target=self._worker_loop, name="webhook-worker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._cv:
            self._cv.notify_all()
        if self._thread is not None:
            self._thread.join(timeout=3.0)

    def recover_stale(self) -> int:
        """Re-queue any 'running' rows left behind by a container crash/restart."""
        now = time.time()
        with self._db_lock, self._conn_factory() as c:
            cur = c.execute(
                "UPDATE webhook_deliveries SET status='queued', next_attempt_at=?, updated_at=? WHERE status='running'",
                (now, now),
            )
            n = cur.rowcount
            c.commit()
        if n:
            log.info("recovered %d in-flight webhook deliveries after restart", n)
        return n

    def enqueue(
        self,
        event_type: str,
        payload: dict[str, Any],
        target_key: str,
        url: str,
        *,
        max_attempts: int | None = None,
    ) -> int:
        """Persist a webhook delivery job and wake the background worker immediately."""
        now = time.time()
        body_str = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        ma = max_attempts if max_attempts is not None else self._max_attempts
        with self._db_lock, self._conn_factory() as c:
            cur = c.execute(
                """INSERT INTO webhook_deliveries(
                    created_at, updated_at, next_attempt_at, status, event_type, target_key, url, payload_json, attempts, max_attempts
                ) VALUES(?,?,?,'queued',?,?,?,?,0,?)""",
                (now, now, now, event_type, target_key, url, body_str, ma),
            )
            did = int(cur.lastrowid)
            c.commit()
        with self._cv:
            self._cv.notify_all()
        return did

    def _claim_one(self, now: float | None = None) -> dict[str, Any] | None:
        ts = time.time() if now is None else float(now)
        with self._db_lock, self._conn_factory() as c:
            row = c.execute(
                "SELECT * FROM webhook_deliveries WHERE status='queued' AND next_attempt_at<=? ORDER BY next_attempt_at ASC, id ASC LIMIT 1",
                (ts,),
            ).fetchone()
            if row is None:
                return None
            cur = c.execute(
                "UPDATE webhook_deliveries SET status='running', attempts=attempts+1, updated_at=? WHERE id=? AND status='queued'",
                (ts, row["id"]),
            )
            c.commit()
            if cur.rowcount != 1:
                return None
            d = dict(row)
            d["attempts"] = int(d["attempts"]) + 1
            d["status"] = "running"
            return d

    def process_one(self, now: float | None = None) -> dict[str, Any] | None:
        """Claim and attempt one due delivery (also used directly in unit tests)."""
        job = self._claim_one(now=now)
        if job is None:
            return None
        did = job["id"]
        attempts = job["attempts"]
        max_attempts = job["max_attempts"]
        url, token, secret = self._resolve(job["target_key"], job["url"])
        body = job["payload_json"].encode("utf-8")
        ts = int(time.time() if now is None else now)
        headers: dict[str, str] = {
            "Content-Type": "application/json; charset=utf-8",
            "X-Event-Type": str(job["event_type"]),
            "X-Webhook-Delivery-Id": str(did),
            "X-Request-ID": f"modem-wh-{did}",
            "X-Webhook-Attempt": str(attempts),
            "X-Webhook-Timestamp": str(ts),
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if secret:
            raw_hex, prefixed = sign_payload(secret, ts, body)
            headers["X-Webhook-Signature-V2"] = raw_hex
            headers["X-Webhook-Signature"] = prefixed

        status_code: int | None = None
        err_msg = ""
        delivered = False
        try:
            if not url:
                raise ValueError("empty webhook target url")
            status_code, detail = self._sender(
                url, body, headers, (DEFAULT_CONNECT_TIMEOUT_S, DEFAULT_READ_TIMEOUT_S)
            )
            if 200 <= status_code < 300:
                delivered = True
            else:
                err_msg = detail
        except Exception as e:
            err_msg = f"{type(e).__name__}: {e}"[:300]

        done_ts = time.time() if now is None else float(now)
        if delivered:
            with self._db_lock, self._conn_factory() as c:
                c.execute(
                    "UPDATE webhook_deliveries SET status='delivered', updated_at=?, last_status_code=?, last_error='' WHERE id=?",
                    (done_ts, status_code, did),
                )
                c.commit()
            log.info("webhook #%d delivered (%s -> %s, attempt %d)", did, job["event_type"], url, attempts)
            job.update(status="delivered", last_status_code=status_code, last_error="")
            self._prune_delivered()
            return job

        if attempts < max_attempts:
            idx = min(attempts - 1, len(self._backoff) - 1) if self._backoff else 0
            delay = self._backoff[idx] if self._backoff else 60
            next_at = done_ts + delay
            with self._db_lock, self._conn_factory() as c:
                c.execute(
                    "UPDATE webhook_deliveries SET status='queued', next_attempt_at=?, updated_at=?, last_status_code=?, last_error=? WHERE id=?",
                    (next_at, done_ts, status_code, err_msg[:300], did),
                )
                c.commit()
            log.warning("webhook #%d failed (attempt %d/%d, retry in %ds): %s", did, attempts, max_attempts, delay, err_msg)
            job.update(status="queued", next_attempt_at=next_at, last_status_code=status_code, last_error=err_msg[:300])
        else:
            with self._db_lock, self._conn_factory() as c:
                c.execute(
                    "UPDATE webhook_deliveries SET status='failed', updated_at=?, last_status_code=?, last_error=? WHERE id=?",
                    (done_ts, status_code, err_msg[:300], did),
                )
                c.commit()
            log.error("webhook #%d permanently failed after %d attempts (%s): %s", did, attempts, url, err_msg)
            job.update(status="failed", last_status_code=status_code, last_error=err_msg[:300])
        return job

    def _prune_delivered(self, keep: int = 1000) -> None:
        try:
            with self._db_lock, self._conn_factory() as c:
                c.execute(
                    "DELETE FROM webhook_deliveries WHERE status='delivered' AND id NOT IN (SELECT id FROM webhook_deliveries WHERE status='delivered' ORDER BY id DESC LIMIT ?)",
                    (keep,),
                )
                c.commit()
        except Exception:
            pass

    def _worker_loop(self) -> None:
        while not self._stop.is_set():
            try:
                did_work = False
                while not self._stop.is_set():
                    job = self.process_one()
                    if job is None:
                        break
                    did_work = True
                if not did_work:
                    with self._cv:
                        self._cv.wait(timeout=self._poll_interval_s)
            except Exception as e:
                log.warning("webhook worker loop error: %s", e)
                time.sleep(1.0)

    def list_deliveries(self, status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 200))
        with self._db_lock, self._conn_factory() as c:
            if status in ("queued", "running", "delivered", "failed"):
                rows = c.execute(
                    "SELECT id, created_at, updated_at, next_attempt_at, status, event_type, target_key, url, attempts, max_attempts, last_status_code, last_error FROM webhook_deliveries WHERE status=? ORDER BY id DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = c.execute(
                    "SELECT id, created_at, updated_at, next_attempt_at, status, event_type, target_key, url, attempts, max_attempts, last_status_code, last_error FROM webhook_deliveries ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [dict(r) for r in rows]

    def retry_delivery(self, delivery_id: int) -> dict[str, Any] | None:
        now = time.time()
        with self._db_lock, self._conn_factory() as c:
            row = c.execute("SELECT * FROM webhook_deliveries WHERE id=?", (int(delivery_id),)).fetchone()
            if row is None:
                return None
            c.execute(
                "UPDATE webhook_deliveries SET status='queued', attempts=0, next_attempt_at=?, updated_at=?, last_error='' WHERE id=?",
                (now, now, int(delivery_id)),
            )
            c.commit()
            updated = c.execute("SELECT id, status, event_type, url, attempts, max_attempts FROM webhook_deliveries WHERE id=?", (int(delivery_id),)).fetchone()
        with self._cv:
            self._cv.notify_all()
        return dict(updated) if updated else None

    def stats(self) -> dict[str, int]:
        counts = {"queued": 0, "running": 0, "delivered": 0, "failed": 0}
        with self._db_lock, self._conn_factory() as c:
            for r in c.execute("SELECT status, COUNT(*) AS n FROM webhook_deliveries GROUP BY status").fetchall():
                if r["status"] in counts:
                    counts[r["status"]] = int(r["n"])
        return counts
