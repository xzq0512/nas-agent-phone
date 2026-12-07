"""Unified logging with automatic secret redaction across all Grokbot-bridge channels."""
from __future__ import annotations

import logging
import os
import re
import sys

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"


class RedactingFilter(logging.Filter):
    _keys = (
        "FEISHU_APP_SECRET",
        "GROKBOT_WEBHOOK_SECRET",
        "BRIDGE_API_TOKEN",
        "MODEM_TOKEN",
        "tenant_access_token",
        "app_secret",
    )
    _query = re.compile(r"(wss?://[^\s?]+)\?\S+")
    _secrets = re.compile(r"(access_key|ticket|access_token|app_secret|token)=[^&\s]+", re.I)

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        for key in self._keys:
            val = os.environ.get(key)
            if val and val in msg:
                msg = msg.replace(val, f"<{key}>")
        msg = self._query.sub(r"\1", msg)
        msg = self._secrets.sub(r"\1=<redacted>", msg)
        record.msg = msg
        record.args = ()
        return True


class RedactingStream:
    def __init__(self, wrapped):
        self._wrapped = wrapped

    def write(self, s):
        if not isinstance(s, str):
            s = str(s)
        rec = logging.LogRecord("redact", logging.INFO, "", 0, s, None, None)
        RedactingFilter().filter(rec)
        return self._wrapped.write(str(rec.msg))

    def flush(self):
        return self._wrapped.flush()

    def isatty(self):
        return False

    def __getattr__(self, name):
        return getattr(self._wrapped, name)


def setup_logging() -> None:
    level_name = (os.environ.get("LOG_LEVEL") or "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    root = logging.getLogger()
    root.handlers.clear()
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    handler.addFilter(RedactingFilter())
    root.addHandler(handler)
    root.setLevel(level)
    logging.getLogger("grokbot-bridge").setLevel(level)
    logging.getLogger("feishu-bridge").setLevel(level)
    sys.stdout = RedactingStream(sys.stdout)
    sys.stderr = RedactingStream(sys.stderr)
    for existing in ("Lark", "lark", "lark_oapi", "lark_oapi.core.log"):
        logging.getLogger(existing).addFilter(RedactingFilter())
