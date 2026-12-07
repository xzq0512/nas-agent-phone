"""Wiki / docx operations as the Grokbot app (tenant_access_token, auto-refresh).

Never use a user-token path. Do not log tokens, secrets, or document bodies.
Writes under the official-guides parent and known GRO-3 live pages are refused.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import urllib.parse
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from core.util import id_prefix

log = logging.getLogger("feishu-bridge")

OPEN_API = "https://open.feishu.cn/open-apis"
DEFAULT_SPACE_ID = ""
DEFAULT_DOMAIN = os.environ.get("FEISHU_DOMAIN", "https://example.feishu.cn")
OFFICIAL_GUIDES_PARENT = os.environ.get("FEISHU_GUIDES_PARENT", "")
# Existing GRO-3 live pages: do not modify.
PROTECTED_NODES = {
    OFFICIAL_GUIDES_PARENT,
    "NjCIw1F3LiP382kl7u7ch4uUnwf",
    "CQmDwV5z2ib1ljk20iQcPHsRnre",
    "OLhjwddShith01kIEyAcqvHInKg",
    "RWpSwgCIZidb7nkXYeOcwXLanpb",
}
PROTECTED_PARENTS = {
    OFFICIAL_GUIDES_PARENT,
    "NjCIw1F3LiP382kl7u7ch4uUnwf",
}

TYPE_KEY = {
    2: "text",
    3: "heading1",
    4: "heading2",
    5: "heading3",
    6: "heading4",
    7: "heading5",
    8: "heading6",
    9: "heading7",
    10: "heading8",
    11: "heading9",
    12: "bullet",
    13: "ordered",
    14: "code",
    15: "quote",
}
URL_RE = re.compile(r"(https?://[^\s]+)")
TOKEN_RE = re.compile(r"^[A-Za-z0-9]{8,80}$")
WRITE_QPS = 3.0
MAX_MARKDOWN = 1_200_000
CHILDREN_BATCH = 50

_token_lock = threading.Lock()
_token_cache: dict[str, Any] = {"token": None, "expire_at": 0.0}
_sess_lock = threading.Lock()
_session: requests.Session | None = None
_write_lock = threading.Lock()
_write_next = 0.0



def as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return bool(value)
    s = str(value).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off", ""):
        return False
    return default


def space_id(value: str | None = None) -> str:
    return (value or os.environ.get("FEISHU_WIKI_SPACE_ID") or DEFAULT_SPACE_ID).strip()


def wiki_url(node_token: str | None) -> str | None:
    if not node_token:
        return None
    domain = (os.environ.get("FEISHU_WIKI_DOMAIN") or DEFAULT_DOMAIN).rstrip("/")
    return f"{domain}/wiki/{node_token}"


def parse_token(*values: Any) -> str:
    """Extract a wiki/docx token from a URL or a raw token string."""
    for raw in values:
        if not raw:
            continue
        s = str(raw).strip()
        if not s:
            continue
        if s.startswith("http://") or s.startswith("https://"):
            path = urllib.parse.urlparse(s).path or ""
            parts = [p for p in path.split("/") if p]
            # .../wiki/TOKEN or .../docx/TOKEN or .../wiki/TOKEN/xxx
            for i, part in enumerate(parts):
                if part in ("wiki", "docx", "docs") and i + 1 < len(parts):
                    cand = parts[i + 1]
                    cand = cand.split("?")[0].split("#")[0]
                    if TOKEN_RE.match(cand):
                        return cand
            if parts and TOKEN_RE.match(parts[-1]):
                return parts[-1]
            continue
        s = s.split("?")[0].split("#")[0].strip().rstrip("/")
        if TOKEN_RE.match(s):
            return s
    return ""


def _session_obj() -> requests.Session:
    global _session
    with _sess_lock:
        if _session is None:
            sess = requests.Session()
            adapter = HTTPAdapter(pool_connections=4, pool_maxsize=8, max_retries=0)
            sess.mount("https://", adapter)
            sess.mount("http://", adapter)
            sess.headers.update({"User-Agent": "feishu-grokbot-bridge/1.2", "Connection": "keep-alive"})
            _session = sess
        return _session


def _tenant_token() -> str:
    with _token_lock:
        now = time.time()
        cached = _token_cache.get("token")
        if cached and now < float(_token_cache.get("expire_at") or 0) - 120:
            return str(cached)
        app_id = (os.environ.get("FEISHU_APP_ID") or "").strip()
        app_secret = (os.environ.get("FEISHU_APP_SECRET") or "").strip()
        if not app_id or not app_secret:
            raise RuntimeError("missing FEISHU_APP_ID or FEISHU_APP_SECRET")
        t0 = time.perf_counter()
        resp = _session_obj().post(
            f"{OPEN_API}/auth/v3/tenant_access_token/internal",
            json={"app_id": app_id, "app_secret": app_secret},
            timeout=(2.5, 10),
        )
        data = {}
        try:
            data = resp.json()
        except Exception:
            data = {}
        token = data.get("tenant_access_token") or ""
        expire = int(data.get("expire") or 0)
        if resp.status_code != 200 or not token or expire <= 0:
            log.warning(
                "phase tenant_token failed http=%s code=%s duration_ms=%s",
                resp.status_code,
                data.get("code"),
                int((time.perf_counter() - t0) * 1000),
            )
            raise RuntimeError("tenant_access_token refresh failed")
        _token_cache["token"] = token
        _token_cache["expire_at"] = now + expire
        log.info(
            "phase tenant_token refreshed expire_in=%s duration_ms=%s",
            expire,
            int((time.perf_counter() - t0) * 1000),
        )
        return str(token)


def _throttle_write() -> None:
    global _write_next
    interval = 1.0 / WRITE_QPS
    with _write_lock:
        now = time.monotonic()
        delay = max(0.0, _write_next - now)
        _write_next = max(now, _write_next) + interval
    if delay:
        time.sleep(delay)


def api(method: str, path: str, body: Any = None, is_write: bool = False, **params) -> dict:
    """Call open.feishu.cn with the app tenant token. Never logs auth or bodies."""
    q = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None and v != ""})
    url = OPEN_API + path + (("?" + q) if q else "")
    last: dict = {"ok": False, "error": "no attempt"}
    for attempt in range(3):
        if is_write:
            _throttle_write()
        t0 = time.perf_counter()
        try:
            token = _tenant_token()
            headers = {"Authorization": f"Bearer {token}"}
            if body is not None:
                headers["Content-Type"] = "application/json; charset=utf-8"
            resp = _session_obj().request(
                method,
                url,
                json=body if body is not None else None,
                headers=headers,
                timeout=(2.5, 90),
            )
            try:
                payload = resp.json()
            except Exception:
                payload = {"code": -1, "msg": "non-json response"}
            ms = int((time.perf_counter() - t0) * 1000)
            http = resp.status_code
            code = payload.get("code")
            if http == 429 or code == 99991400:
                log.info("phase feishu_api rate_limited path=%s attempt=%s duration_ms=%s", path, attempt + 1, ms)
                time.sleep(0.6 * (attempt + 1))
                last = {"ok": False, "http": http, "code": code, "error": "rate limited", "duration_ms": ms}
                continue
            if http == 401 or code in (99991663, 99991668, 99991677, 99991661):
                with _token_lock:
                    _token_cache["token"] = None
                    _token_cache["expire_at"] = 0.0
                log.warning("phase feishu_api auth_error path=%s http=%s code=%s duration_ms=%s", path, http, code, ms)
                last = {"ok": False, "http": http, "code": code, "error": "auth failed", "duration_ms": ms}
                continue
            if http >= 400 or (code not in (None, 0)):
                msg = payload.get("msg") or payload.get("error") or "feishu api error"
                log.warning(
                    "phase feishu_api error path=%s http=%s code=%s duration_ms=%s msg=%s",
                    path,
                    http,
                    code,
                    ms,
                    str(msg)[:160],
                )
                return {"ok": False, "http": http, "code": code, "error": str(msg), "duration_ms": ms}
            data = payload.get("data") if isinstance(payload.get("data"), dict) or isinstance(payload.get("data"), list) else payload.get("data", payload)
            if data is None:
                data = {}
            return {"ok": True, "http": http, "code": 0, "data": data, "duration_ms": ms, "_raw": payload}
        except Exception as exc:
            ms = int((time.perf_counter() - t0) * 1000)
            last = {"ok": False, "error": type(exc).__name__, "duration_ms": ms}
            time.sleep(0.3 * (attempt + 1))
    return last


def _node_summary(node: dict | None) -> dict:
    node = node or {}
    token = node.get("node_token") or ""
    return {
        "title": node.get("title"),
        "node_token": token,
        "obj_token": node.get("obj_token"),
        "obj_type": node.get("obj_type"),
        "node_type": node.get("node_type"),
        "parent_node_token": node.get("parent_node_token") or "",
        "has_child": node.get("has_child"),
        "space_id": node.get("space_id") or node.get("spaceId"),
        "url": wiki_url(token) if token else None,
    }


def _refuse_write(token: str | None, parent: str | None = None, *, creating: bool = False) -> dict | None:
    tok = (token or "").strip()
    par = (parent or "").strip()
    if creating and par in PROTECTED_PARENTS:
        return {"ok": False, "error": "refusing to create under a protected parent (official guides / GRO-3)"}
    if tok and tok in PROTECTED_NODES:
        return {"ok": False, "error": "refusing to modify a protected wiki node"}
    if par and par in PROTECTED_PARENTS and not creating:
        return {"ok": False, "error": "refusing to write under a protected parent (official guides / GRO-3)"}
    return None


def list_nodes(
    space_id_value: str | None = None,
    parent_node_token: str | None = None,
    parent_url: str | None = None,
    page_token: str | None = None,
    page_size: int | None = None,
    fetch_all: bool = False,
) -> dict:
    t0 = time.perf_counter()
    fetch_all = as_bool(fetch_all, False)
    sid = space_id(space_id_value)
    parent = parse_token(parent_node_token, parent_url) or None
    size = int(page_size or 50)
    size = max(1, min(size, 50))
    items: list[dict] = []
    pt = page_token or None
    pages = 0
    has_more = False
    next_token = None
    while True:
        pages += 1
        res = api(
            "GET",
            f"/wiki/v2/spaces/{sid}/nodes",
            parent_node_token=parent,
            page_token=pt,
            page_size=size,
        )
        if not res.get("ok"):
            res["duration_ms"] = int((time.perf_counter() - t0) * 1000)
            return res
        data = res.get("data") or {}
        chunk = data.get("items") or []
        items.extend(_node_summary(n) for n in chunk if isinstance(n, dict))
        has_more = bool(data.get("has_more"))
        next_token = data.get("page_token") or None
        if not fetch_all or not has_more or not next_token or pages >= 20 or len(items) >= 500:
            break
        pt = next_token
    log.info(
        "phase wiki_list_nodes space_len=%s parent=%s count=%s pages=%s duration_ms=%s",
        len(sid),
        id_prefix(parent) if parent else "ROOT",
        len(items),
        pages,
        int((time.perf_counter() - t0) * 1000),
    )
    return {
        "ok": True,
        "space_id": sid,
        "parent_node_token": parent or "",
        "count": len(items),
        "has_more": has_more if not fetch_all else False,
        "page_token": next_token if has_more and not fetch_all else None,
        "items": items,
        "duration_ms": int((time.perf_counter() - t0) * 1000),
    }


def get_node(token: str | None = None, url: str | None = None) -> dict:
    t0 = time.perf_counter()
    tok = parse_token(token, url)
    if not tok:
        return {"ok": False, "error": "token or url required"}
    res = api("GET", "/wiki/v2/spaces/get_node", token=tok)
    if not res.get("ok"):
        res["duration_ms"] = int((time.perf_counter() - t0) * 1000)
        return res
    data = res.get("data") or {}
    node = data.get("node") if isinstance(data.get("node"), dict) else data
    summary = _node_summary(node)
    log.info(
        "phase wiki_get_node token=%s title_len=%s duration_ms=%s",
        id_prefix(tok),
        len(summary.get("title") or ""),
        int((time.perf_counter() - t0) * 1000),
    )
    return {"ok": True, **summary, "duration_ms": int((time.perf_counter() - t0) * 1000)}


def _blocks_to_text(items: list[dict]) -> str:
    parts: list[str] = []
    for b in items:
        for v in b.values() if isinstance(b, dict) else []:
            if isinstance(v, dict) and "elements" in v:
                buf = []
                for el in v.get("elements") or []:
                    if not isinstance(el, dict):
                        continue
                    tr = el.get("text_run") or {}
                    buf.append(tr.get("content") or "")
                    link = ((tr.get("text_element_style") or {}).get("link") or {}).get("url") or ""
                    if link:
                        try:
                            buf.append(" " + urllib.parse.unquote(link) + " ")
                        except Exception:
                            buf.append(" " + str(link) + " ")
                if buf:
                    parts.append("".join(buf))
    return "\n".join(parts)


def read_page(token: str | None = None, url: str | None = None, max_chars: int | None = None) -> dict:
    t0 = time.perf_counter()
    tok = parse_token(token, url)
    if not tok:
        return {"ok": False, "error": "token or url required"}
    node_res = get_node(tok)
    obj_token = tok
    meta = {}
    if node_res.get("ok"):
        meta = {k: node_res.get(k) for k in ("title", "node_token", "obj_token", "obj_type", "parent_node_token", "space_id", "url", "has_child", "node_type")}
        obj_token = node_res.get("obj_token") or tok
    else:
        # Might already be a docx obj_token
        meta = {"node_token": None, "obj_token": tok, "url": wiki_url(tok)}
    text = ""
    raw = api("GET", f"/docx/v1/documents/{obj_token}/raw_content")
    if raw.get("ok"):
        data = raw.get("data") or {}
        text = data.get("content") or ""
    if not text:
        items: list[dict] = []
        pt = None
        for _ in range(20):
            res = api("GET", f"/docx/v1/documents/{obj_token}/blocks", page_size=500, page_token=pt)
            if not res.get("ok"):
                if not items:
                    res["duration_ms"] = int((time.perf_counter() - t0) * 1000)
                    return res
                break
            data = res.get("data") or {}
            items.extend(data.get("items") or [])
            if not data.get("has_more"):
                break
            pt = data.get("page_token")
            if not pt:
                break
        text = _blocks_to_text(items)
    limit = int(max_chars or 20000)
    truncated = len(text) > limit
    excerpt = text[:limit]
    log.info(
        "phase wiki_read token=%s obj=%s chars=%s truncated=%s duration_ms=%s",
        id_prefix(meta.get("node_token") or tok),
        id_prefix(obj_token),
        len(text),
        int(truncated),
        int((time.perf_counter() - t0) * 1000),
    )
    return {
        "ok": True,
        **meta,
        "chars": len(text),
        "truncated": truncated,
        "text": excerpt,
        "duration_ms": int((time.perf_counter() - t0) * 1000),
    }


def _strip_readonly(block: dict) -> dict:
    b = dict(block)
    b.pop("parent_id", None)
    b.pop("comment_ids", None)
    if b.get("block_type") == 31 and isinstance(b.get("table"), dict):
        prop = b["table"].get("property")
        if isinstance(prop, dict):
            prop.pop("merge_info", None)
    return b


def _replace_image_blocks(blocks: list[dict]) -> tuple[list[dict], int]:
    out = []
    changed = 0
    for b in blocks:
        if b.get("block_type") == 27:
            changed += 1
            out.append({
                "block_id": b.get("block_id"),
                "children": [],
                "block_type": 2,
                "text": {"elements": [{"text_run": {"content": "【图片】"}}]},
            })
        else:
            out.append(b)
    return out, changed


def convert_markdown(md: str) -> dict:
    md2 = re.sub(r"!\[([^\]]*)\]\((https?://[^)]+)\)", r"\1 \2", md or "")
    res = api("POST", "/docx/v1/documents/blocks/convert", {"content_type": "markdown", "content": md2}, is_write=True)
    if not res.get("ok"):
        return res
    data = res.get("data") or {}
    blocks = [_strip_readonly(b) for b in (data.get("blocks") or []) if isinstance(b, dict)]
    blocks, nimg = _replace_image_blocks(blocks)
    first = data.get("first_level_block_ids") or []
    log.info(
        "phase wiki_convert blocks=%s first=%s images_replaced=%s duration_ms=%s",
        len(blocks),
        len(first),
        nimg,
        res.get("duration_ms"),
    )
    return {
        "ok": True,
        "blocks": blocks,
        "first_level_block_ids": first,
        "images_replaced": nimg,
        "block_count": len(blocks),
        "first_count": len(first),
        "duration_ms": res.get("duration_ms"),
    }


def _text_elements(s: str) -> list[dict]:
    els: list[dict] = []

    def add_text(chunk: str, bold: bool = False, url: str | None = None) -> None:
        if not chunk:
            return
        style: dict = {}
        if bold:
            style["bold"] = True
        if url:
            style["link"] = {"url": urllib.parse.quote(url, safe=":/?#[]@!$&'()*+,;=-._~")}
        for i in range(0, len(chunk), 8000):
            tr: dict[str, Any] = {"content": chunk[i:i + 8000]}
            if style:
                tr["text_element_style"] = dict(style)
            els.append({"text_run": tr})

    def consume_plain(plain: str, bold: bool = False) -> None:
        pos = 0
        for m in URL_RE.finditer(plain):
            add_text(plain[pos:m.start()], bold=bold)
            add_text(m.group(1), bold=bold, url=m.group(1).rstrip(")。,，；;"))
            pos = m.end()
        add_text(plain[pos:], bold=bold)

    pos = 0
    token_re = re.compile(r"\[([^\]]+)\]\((https?://[^)]+)\)|\*\*(.+?)\*\*")
    for m in token_re.finditer(s):
        consume_plain(s[pos:m.start()])
        if m.group(1) is not None:
            add_text(m.group(1), url=m.group(2))
        else:
            consume_plain(m.group(3), bold=True)
        pos = m.end()
    consume_plain(s[pos:])
    if not els:
        els.append({"text_run": {"content": " "}})
    return els


def _md_block(btype: int, content: str = "") -> dict:
    if btype == 22:
        return {"block_type": 22, "divider": {}}
    key = TYPE_KEY[btype]
    payload: dict[str, Any] = {"elements": _text_elements(content)}
    if btype == 14:
        payload["style"] = {"language": 1}
    return {"block_type": btype, key: payload}


def md_to_blocks(md: str) -> list[dict]:
    lines = (md or "").splitlines()
    out: list[dict] = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        if line.strip() == "```" or line.startswith("```"):
            i += 1
            buf = []
            while i < n and not lines[i].startswith("```"):
                buf.append(lines[i])
                i += 1
            if i < n and lines[i].startswith("```"):
                i += 1
            out.append(_md_block(14, "\n".join(buf)))
            continue
        if line.strip() in ("---", "***", "___"):
            out.append(_md_block(22))
            i += 1
            continue
        m = re.match(r"^(#{1,9})\s+(.*)$", line)
        if m:
            out.append(_md_block(2 + len(m.group(1)), m.group(2).strip()))
            i += 1
            continue
        if line.startswith("> ") or line.strip() == ">":
            buf = []
            while i < n and (lines[i].startswith("> ") or lines[i].strip() == ">"):
                buf.append(lines[i][2:] if lines[i].startswith("> ") else "")
                i += 1
            out.append(_md_block(15, "\n".join(buf).strip() or " "))
            continue
        m = re.match(r"^[-*]\s+(.*)$", line)
        if m:
            out.append(_md_block(12, m.group(1)))
            i += 1
            continue
        m = re.match(r"^\d+\.\s+(.*)$", line)
        if m:
            out.append(_md_block(13, m.group(1)))
            i += 1
            continue
        if not line.strip():
            i += 1
            continue
        buf = [line]
        i += 1
        while i < n:
            nxt = lines[i]
            if (
                not nxt.strip()
                or nxt.strip() in ("---", "***", "___")
                or nxt.startswith("#")
                or nxt.startswith("> ")
                or nxt.startswith("```")
                or re.match(r"^[-*]\s+", nxt)
                or re.match(r"^\d+\.\s+", nxt)
            ):
                break
            buf.append(nxt)
            i += 1
        out.append(_md_block(2, "\n".join(buf)))
    return out


def _insert_convert(doc_id: str, first_ids: list, blocks: list[dict]) -> dict:
    if len(blocks) > 1000 or len(first_ids) > 1000:
        return {"ok": False, "error": "too many convert blocks for a single descendant insert", "block_count": len(blocks)}
    return api(
        "POST",
        f"/docx/v1/documents/{doc_id}/blocks/{doc_id}/descendant",
        {"index": -1, "children_id": first_ids, "descendants": blocks},
        is_write=True,
        document_revision_id=-1,
    )


def _insert_children(doc_id: str, blocks: list[dict]) -> dict:
    written = 0
    for i in range(0, len(blocks), CHILDREN_BATCH):
        chunk = blocks[i:i + CHILDREN_BATCH]
        res = api(
            "POST",
            f"/docx/v1/documents/{doc_id}/blocks/{doc_id}/children",
            {"index": -1, "children": chunk},
            is_write=True,
            document_revision_id=-1,
        )
        if not res.get("ok"):
            res["written_blocks"] = written
            return res
        written += len(chunk)
    return {"ok": True, "written_blocks": written, "method": "children"}


def write_page(
    token: str | None = None,
    url: str | None = None,
    markdown: str | None = None,
    content: str | None = None,
    mode: str = "append",
    dry_run: bool = False,
) -> dict:
    t0 = time.perf_counter()
    dry_run = as_bool(dry_run, False)
    tok = parse_token(token, url)
    md = markdown if markdown is not None else (content or "")
    if not tok:
        return {"ok": False, "error": "token or url required"}
    if not str(md).strip():
        return {"ok": False, "error": "markdown/content required"}
    if len(str(md)) > MAX_MARKDOWN:
        return {"ok": False, "error": "markdown too large"}
    if (mode or "append") not in ("append",):
        return {"ok": False, "error": "only mode=append is supported"}
    node = get_node(tok)
    obj_token = tok
    parent = ""
    if node.get("ok"):
        obj_token = node.get("obj_token") or tok
        parent = node.get("parent_node_token") or ""
        refused = _refuse_write(node.get("node_token") or tok, parent)
        if refused:
            refused["duration_ms"] = int((time.perf_counter() - t0) * 1000)
            return refused
    else:
        refused = _refuse_write(tok, None)
        if refused:
            refused["duration_ms"] = int((time.perf_counter() - t0) * 1000)
            return refused

    if dry_run:
        conv = convert_markdown(str(md))
        fallback_count = len(md_to_blocks(str(md)))
        return {
            "ok": True,
            "dry_run": True,
            "would_write": True,
            "node_token": node.get("node_token") if node.get("ok") else tok,
            "obj_token": obj_token,
            "url": node.get("url") if node.get("ok") else wiki_url(tok),
            "convert_ok": bool(conv.get("ok")),
            "convert_blocks": conv.get("block_count") if conv.get("ok") else None,
            "convert_error": conv.get("error") if not conv.get("ok") else None,
            "fallback_children_blocks": fallback_count,
            "duration_ms": int((time.perf_counter() - t0) * 1000),
        }

    method = None
    conv = convert_markdown(str(md))
    if conv.get("ok") and conv.get("first_level_block_ids") and conv.get("blocks"):
        ins = _insert_convert(obj_token, conv["first_level_block_ids"], conv["blocks"])
        if ins.get("ok"):
            method = "convert"
        else:
            log.info("phase wiki_write convert insert failed, falling back to children")
    if method is None:
        blocks = md_to_blocks(str(md))
        if not blocks:
            return {"ok": False, "error": "no blocks produced from markdown", "duration_ms": int((time.perf_counter() - t0) * 1000)}
        ins = _insert_children(obj_token, blocks)
        if not ins.get("ok"):
            ins["duration_ms"] = int((time.perf_counter() - t0) * 1000)
            return ins
        method = "children"

    log.info(
        "phase wiki_write token=%s method=%s duration_ms=%s",
        id_prefix(node.get("node_token") or tok),
        method,
        int((time.perf_counter() - t0) * 1000),
    )
    return {
        "ok": True,
        "node_token": node.get("node_token") if node.get("ok") else tok,
        "obj_token": obj_token,
        "url": node.get("url") if node.get("ok") else wiki_url(tok),
        "title": node.get("title") if node.get("ok") else None,
        "method": method,
        "duration_ms": int((time.perf_counter() - t0) * 1000),
    }


def create_page(
    title: str,
    parent_node_token: str | None = None,
    parent_url: str | None = None,
    space_id_value: str | None = None,
    markdown: str | None = None,
    content: str | None = None,
    dry_run: bool = False,
) -> dict:
    t0 = time.perf_counter()
    dry_run = as_bool(dry_run, False)
    title = (title or "").strip()
    if not title:
        return {"ok": False, "error": "title required"}
    if len(title) > 800:
        return {"ok": False, "error": "title too long"}
    parent = parse_token(parent_node_token, parent_url) or ""
    refused = _refuse_write(None, parent, creating=True)
    if refused:
        refused["duration_ms"] = int((time.perf_counter() - t0) * 1000)
        return refused
    # If parent is itself a protected node used as a folder, still refuse.
    if parent:
        parent_node = get_node(parent)
        if parent_node.get("ok"):
            refused = _refuse_write(parent_node.get("node_token"), parent_node.get("parent_node_token"), creating=True)
            if parent_node.get("node_token") in PROTECTED_PARENTS:
                refused = {"ok": False, "error": "refusing to create under a protected parent (official guides / GRO-3)"}
            if refused:
                refused["duration_ms"] = int((time.perf_counter() - t0) * 1000)
                return refused
    sid = space_id(space_id_value)
    body = {"obj_type": "docx", "node_type": "origin", "title": title}
    if parent:
        body["parent_node_token"] = parent
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "would_create": True,
            "title": title,
            "space_id": sid,
            "parent_node_token": parent or "",
            "has_body": bool((markdown or content or "").strip()),
            "duration_ms": int((time.perf_counter() - t0) * 1000),
        }
    res = api("POST", f"/wiki/v2/spaces/{sid}/nodes", body, is_write=True)
    if not res.get("ok"):
        res["duration_ms"] = int((time.perf_counter() - t0) * 1000)
        return res
    data = res.get("data") or {}
    node = data.get("node") if isinstance(data.get("node"), dict) else data
    summary = _node_summary(node)
    result = {"ok": True, **summary, "created": True}
    body_md = markdown if markdown is not None else content
    if body_md and str(body_md).strip():
        written = write_page(token=summary.get("node_token") or summary.get("obj_token"), markdown=str(body_md))
        result["write_ok"] = bool(written.get("ok"))
        result["write_method"] = written.get("method")
        if not written.get("ok"):
            result["write_error"] = written.get("error")
    result["duration_ms"] = int((time.perf_counter() - t0) * 1000)
    log.info(
        "phase wiki_create title_len=%s parent=%s node=%s duration_ms=%s",
        len(title),
        id_prefix(parent) if parent else "ROOT",
        id_prefix(summary.get("node_token")),
        result["duration_ms"],
    )
    return result


def rename_node(token: str | None = None, url: str | None = None, title: str | None = None, dry_run: bool = False) -> dict:
    t0 = time.perf_counter()
    dry_run = as_bool(dry_run, False)
    tok = parse_token(token, url)
    title = (title or "").strip()
    if not tok:
        return {"ok": False, "error": "token or url required"}
    if not title:
        return {"ok": False, "error": "title required"}
    if len(title) > 800:
        return {"ok": False, "error": "title too long"}
    node = get_node(tok)
    if not node.get("ok"):
        node["duration_ms"] = int((time.perf_counter() - t0) * 1000)
        return node
    refused = _refuse_write(node.get("node_token"), node.get("parent_node_token"))
    if refused:
        refused["duration_ms"] = int((time.perf_counter() - t0) * 1000)
        return refused
    sid = node.get("space_id") or space_id()
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "would_rename": True,
            "node_token": node.get("node_token"),
            "old_title": node.get("title"),
            "new_title": title,
            "url": node.get("url"),
            "duration_ms": int((time.perf_counter() - t0) * 1000),
        }
    res = api(
        "POST",
        f"/wiki/v2/spaces/{sid}/nodes/{node.get('node_token')}/update_title",
        {"title": title},
        is_write=True,
    )
    if not res.get("ok"):
        res["duration_ms"] = int((time.perf_counter() - t0) * 1000)
        return res
    log.info(
        "phase wiki_rename token=%s duration_ms=%s",
        id_prefix(node.get("node_token")),
        int((time.perf_counter() - t0) * 1000),
    )
    return {
        "ok": True,
        "node_token": node.get("node_token"),
        "title": title,
        "url": node.get("url"),
        "duration_ms": int((time.perf_counter() - t0) * 1000),
    }


def move_node(
    token: str | None = None,
    url: str | None = None,
    target_parent_token: str | None = None,
    target_parent_url: str | None = None,
    dry_run: bool = False,
) -> dict:
    t0 = time.perf_counter()
    dry_run = as_bool(dry_run, False)
    tok = parse_token(token, url)
    target = parse_token(target_parent_token, target_parent_url)
    if not tok:
        return {"ok": False, "error": "token or url required"}
    if not target:
        return {"ok": False, "error": "target_parent_token or target_parent_url required"}
    node = get_node(tok)
    if not node.get("ok"):
        node["duration_ms"] = int((time.perf_counter() - t0) * 1000)
        return node
    refused = _refuse_write(node.get("node_token"), node.get("parent_node_token"))
    if refused:
        refused["duration_ms"] = int((time.perf_counter() - t0) * 1000)
        return refused
    refused = _refuse_write(None, target, creating=True)
    if refused:
        refused["error"] = "refusing to move under a protected parent (official guides / GRO-3)"
        refused["duration_ms"] = int((time.perf_counter() - t0) * 1000)
        return refused
    sid = node.get("space_id") or space_id()
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "would_move": True,
            "node_token": node.get("node_token"),
            "from_parent": node.get("parent_node_token"),
            "to_parent": target,
            "url": node.get("url"),
            "duration_ms": int((time.perf_counter() - t0) * 1000),
        }
    res = api(
        "POST",
        f"/wiki/v2/spaces/{sid}/nodes/{node.get('node_token')}/move",
        {"target_space_id": sid, "target_parent_token": target},
        is_write=True,
    )
    if not res.get("ok"):
        res["duration_ms"] = int((time.perf_counter() - t0) * 1000)
        return res
    log.info(
        "phase wiki_move token=%s to=%s duration_ms=%s",
        id_prefix(node.get("node_token")),
        id_prefix(target),
        int((time.perf_counter() - t0) * 1000),
    )
    return {
        "ok": True,
        "node_token": node.get("node_token"),
        "target_parent_token": target,
        "url": node.get("url"),
        "duration_ms": int((time.perf_counter() - t0) * 1000),
    }
