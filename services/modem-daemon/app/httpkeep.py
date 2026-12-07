"""Tiny keep-alive HTTPS pool: reuses TLS connections to the LLM / TTS APIs (saves ~0.2-0.5 s per request)."""
from __future__ import annotations

import http.client
import ssl
import threading
import time
import urllib.parse

_ctx = ssl.create_default_context()
_IDLE_TTL_S = 20.0
_pool: dict[str, list[tuple[http.client.HTTPConnection, float]]] = {}
_lock = threading.Lock()


def _pool_key(scheme: str, netloc: str) -> str:
    return f"{scheme}://{netloc}"


def _new_conn(scheme: str, netloc: str) -> http.client.HTTPConnection:
    if scheme == "http":
        return http.client.HTTPConnection(netloc, timeout=30)
    return http.client.HTTPSConnection(netloc, timeout=30, context=_ctx)


def _close_quietly(c: http.client.HTTPConnection) -> None:
    try:
        c.close()
    except Exception:
        pass


def _clear_pool(key: str) -> None:
    with _lock:
        stale = _pool.pop(key, [])
    for c, _ in stale:
        _close_quietly(c)


def _take(scheme: str, netloc: str) -> http.client.HTTPConnection:
    key = _pool_key(scheme, netloc)
    now = time.monotonic()
    expired: list[http.client.HTTPConnection] = []
    chosen: http.client.HTTPConnection | None = None
    with _lock:
        lst = _pool.get(key)
        while lst:
            c, ts = lst.pop()
            if now - ts <= _IDLE_TTL_S:
                chosen = c
                break
            expired.append(c)
    for c in expired:
        _close_quietly(c)
    if chosen is not None:
        return chosen
    return _new_conn(scheme, netloc)


def _give(key: str, c: http.client.HTTPConnection) -> None:
    now = time.monotonic()
    with _lock:
        lst = _pool.setdefault(key, [])
        if len(lst) < 4:
            lst.append((c, now))
            return
    _close_quietly(c)


def warm(url: str) -> None:
    """Open a connection ahead of time (TCP + TLS) so the first real request skips the handshake."""
    u = urllib.parse.urlsplit(url)
    scheme = (u.scheme or "https").lower()
    key = _pool_key(scheme, u.netloc)
    c = _new_conn(scheme, u.netloc)
    try:
        c.connect()
        _give(key, c)
    except OSError:
        _close_quietly(c)


def _open(url: str, body: bytes, headers: dict):
    u = urllib.parse.urlsplit(url)
    scheme = (u.scheme or "https").lower()
    key = _pool_key(scheme, u.netloc)
    path = u.path + ("?" + u.query if u.query else "")
    for attempt in (0, 1):
        c = _take(scheme, u.netloc) if attempt == 0 else _new_conn(scheme, u.netloc)
        try:
            c.request("POST", path, body=body, headers=headers)
            r = c.getresponse()
            return key, c, r
        except (http.client.HTTPException, OSError):
            _close_quietly(c)       # stale pooled connection: clear pool and retry once on a fresh socket
            if attempt == 0:
                _clear_pool(key)
            else:
                raise


def post(url: str, body: bytes, headers: dict) -> bytes:
    host, c, r = _open(url, body, headers)
    try:
        data = r.read()
    except Exception:
        _close_quietly(c)
        raise
    if r.will_close:
        _close_quietly(c)
    else:
        _give(host, c)
    if r.status >= 400:
        raise RuntimeError(f"HTTP {r.status}: {data[:300]!r}")
    return data


def post_lines(url: str, body: bytes, headers: dict, cancel_cb_out: list | None = None):
    """POST and yield the response line by line (SSE). An abandoned or aborted generator closes its connection."""
    host, c, r = _open(url, body, headers)
    if r.status >= 400:
        data = r.read()
        _close_quietly(c)
        raise RuntimeError(f"HTTP {r.status}: {data[:300]!r}")
    aborted = threading.Event()

    def _abort() -> None:
        aborted.set()
        try:
            sock = getattr(c, "sock", None)
            if sock is not None:
                try:
                    import socket
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            _close_quietly(c)
        except Exception:
            pass

    if cancel_cb_out is not None:
        cancel_cb_out.append(_abort)

    finished = False
    try:
        while not aborted.is_set():
            try:
                line = r.readline()
            except OSError:
                if aborted.is_set():
                    break
                raise
            if not line:
                break
            yield line
        finished = not aborted.is_set()
    finally:
        if finished and not r.will_close:
            _give(host, c)
        else:
            _close_quietly(c)