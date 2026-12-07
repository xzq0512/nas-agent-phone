"""Shared keep-alive HTTP client & dispatcher to GrokBot cloud webhook (`GROKBOT_WEBHOOK_URL`).

Shared across Feishu IM, Phone Voice, and future Grokbot-bridge channels.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import Any
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter

log = logging.getLogger("grokbot-bridge.webhook")

_session: requests.Session | None = None
_session_lock = threading.Lock()
_warmup_started = False
_stats: dict[str, Any] = {
    "last_webhook_ok": None,
    "last_webhook_at": None,
    "dispatched_total": 0,
    "failed_total": 0,
}


def get_session() -> requests.Session:
    global _session
    with _session_lock:
        if _session is None:
            sess = requests.Session()
            adapter = HTTPAdapter(pool_connections=6, pool_maxsize=12, max_retries=0)
            sess.mount("https://", adapter)
            sess.mount("http://", adapter)
            sess.headers.update({"User-Agent": "grokbot-bridge/2.0", "Connection": "keep-alive"})
            _session = sess
        return _session


def webhook_origin() -> tuple[str, str] | None:
    url = (os.environ.get("GROKBOT_WEBHOOK_URL") or "").strip()
    if not url:
        return None
    parts = urlparse(url)
    if not parts.netloc:
        return None
    return (parts.scheme or "https", parts.netloc)


def ping_origin(reason: str = "keepalive") -> None:
    origin = webhook_origin()
    if not origin:
        return
    scheme, host = origin
    t0 = time.perf_counter()
    try:
        resp = get_session().get(f"{scheme}://{host}/", timeout=(2.5, 5.0), allow_redirects=False)
        ms = int((time.perf_counter() - t0) * 1000)
        if reason == "warmup" or ms >= 800:
            log.info("phase %s webhook host=%s status=%s duration_ms=%s", reason, host, resp.status_code, ms)
    except Exception as exc:
        ms = int((time.perf_counter() - t0) * 1000)
        log.info("phase %s webhook host=%s err=%s duration_ms=%s", reason, host, type(exc).__name__, ms)


def start_keepalive() -> None:
    global _warmup_started
    with _session_lock:
        if _warmup_started:
            return
        _warmup_started = True

    def _run() -> None:
        ping_origin("warmup")
        while True:
            time.sleep(30)
            try:
                ping_origin("keepalive")
            except Exception:
                pass

    threading.Thread(target=_run, name="gb-webhook-ka", daemon=True).start()


def post_to_grokbot(payload: dict[str, Any], retries: int = 3, timeout: tuple[float, float] = (3.0, 10.0)) -> tuple[bool, int | None, str]:
    """POST an event payload to GrokBot webhook with keep-alive & retry."""
    url = (os.environ.get("GROKBOT_WEBHOOK_URL") or "").strip()
    secret = (os.environ.get("GROKBOT_WEBHOOK_SECRET") or "").strip()
    if not url or not secret:
        return False, None, "missing_webhook_config"
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Authorization": f"Bearer {secret}", "Content-Type": "application/json"}
    sess = get_session()
    last_err = ""
    last_code: int | None = None
    for attempt in range(max(1, retries)):
        try:
            resp = sess.post(url, data=body, headers=headers, timeout=timeout)
            last_code = int(resp.status_code)
            if 200 <= last_code < 300:
                _stats["last_webhook_ok"] = True
                _stats["last_webhook_at"] = time.time()
                _stats["dispatched_total"] += 1
                return True, last_code, "ok"
            last_err = f"status={last_code}"
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"
        if attempt + 1 < retries:
            time.sleep(0.25)
    _stats["last_webhook_ok"] = False
    _stats["last_webhook_at"] = time.time()
    _stats["failed_total"] += 1
    return False, last_code, last_err


def stats() -> dict[str, Any]:
    origin = webhook_origin()
    return {
        "webhook_host": origin[1] if origin else None,
        **_stats,
    }
