"""Official three-step docx image insert as the Grokbot app (tenant_access_token).

Steps (Feishu FAQ 如何插入图片 + drive v1 medias upload_all):
1. Create an empty image block (block_type=27)
2. POST /open-apis/drive/v1/medias/upload_all with parent_type=docx_image,
   parent_node=<image block_id>, and extra.drive_route_token
3. PATCH the block with replace_image.token = file_token

Never logs auth tokens, file bytes, or file_token values.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import time
from typing import Any

from channels.feishu.wiki import (
    _refuse_write,
    _session_obj,
    _tenant_token,
    _throttle_write,
    api,
    as_bool,
    get_node,
    parse_token,
    wiki_url,
)
from core.util import id_prefix

log = logging.getLogger("feishu-bridge")

OPEN_API = "https://open.feishu.cn/open-apis"
MAX_IMAGE_BYTES = 20 * 1024 * 1024  # official upload_all limit
ALLOWED_EXT = {
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".gif",
    ".bmp",
    ".ico",
    ".tif",
    ".tiff",
    ".heic",
}


def _safe_filename(name: str) -> str:
    base = os.path.basename(name or "").strip() or "image.png"
    base = re.sub(r"[^\w.\-()\u4e00-\u9fff]+", "_", base).strip("._") or "image.png"
    if len(base) > 250:
        root, ext = os.path.splitext(base)
        base = root[: 250 - len(ext)] + ext
    return base


def _ext_ok(name: str) -> bool:
    return os.path.splitext(name)[1].lower() in ALLOWED_EXT


def _looks_like_image(data: bytes) -> bool:
    if len(data) < 12:
        return False
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    if data.startswith(b"\xff\xd8\xff"):
        return True
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return True
    if data.startswith(b"BM"):
        return True
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return True
    if data.startswith(b"\x00\x00\x01\x00") or data.startswith(b"\x00\x00\x02\x00"):
        return True
    if data[:4] in (b"II*\x00", b"MM\x00*"):
        return True
    if data[4:8] == b"ftyp" and data[8:12].lower() in {b"heic", b"heix", b"heif", b"mif1"}:
        return True
    return False


def _allowed_host_path(path: str) -> str | None:
    raw = (path or "").strip()
    if not raw:
        return None
    p = os.path.abspath(raw)
    roots = [
        os.path.abspath(os.environ.get("DATA_DIR") or "/data"),
        "/tmp",
    ]
    if not any(p == root or p.startswith(root + os.sep) for root in roots):
        return None
    name = os.path.basename(p).lower()
    if name.startswith(".env") or any(s in name for s in ("token", "secret", "password", "credential")):
        return None
    return p


def _load_image(file_path: str | None, image_base64: str | None, file_name: str | None) -> dict:
    name = _safe_filename(file_name or (os.path.basename(file_path) if file_path else "") or "image.png")
    if not _ext_ok(name):
        return {"ok": False, "error": "unsupported image extension; use jpg/jpeg/png/webp/gif/bmp/ico/tiff/heic"}
    data: bytes | None = None
    source = None
    if image_base64:
        raw = str(image_base64).strip()
        if "," in raw and raw.lower().startswith("data:"):
            raw = raw.split(",", 1)[1]
        try:
            data = base64.b64decode(raw, validate=False)
        except Exception:
            return {"ok": False, "error": "image_base64 is not valid base64"}
        source = "image_base64"
    elif file_path:
        allowed = _allowed_host_path(str(file_path))
        if not allowed:
            return {
                "ok": False,
                "error": "file_path must be under /data or /tmp and must not be a credential file",
            }
        if not os.path.isfile(allowed):
            return {"ok": False, "error": "file_path not found"}
        size = os.path.getsize(allowed)
        if size <= 0:
            return {"ok": False, "error": "image file is empty"}
        if size > MAX_IMAGE_BYTES:
            return {"ok": False, "error": "image exceeds 20MB upload_all limit", "size_bytes": size}
        try:
            with open(allowed, "rb") as fh:
                data = fh.read()
        except OSError:
            return {"ok": False, "error": "file_path could not be read"}
        source = "file_path"
        if not file_name:
            name = _safe_filename(os.path.basename(allowed))
    else:
        return {"ok": False, "error": "image_base64 or file_path required"}
    if not data:
        return {"ok": False, "error": "image file is empty"}
    if len(data) > MAX_IMAGE_BYTES:
        return {"ok": False, "error": "image exceeds 20MB upload_all limit", "size_bytes": len(data)}
    if not _looks_like_image(data):
        return {"ok": False, "error": "bytes are not a recognized image format"}
    return {"ok": True, "content": data, "file_name": name, "size_bytes": len(data), "source": source}


def _api_error_payload(payload: dict, http: int, ms: int, path: str) -> dict:
    code = payload.get("code")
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


def _upload_docx_image(block_id: str, file_name: str, content: bytes, drive_route_token: str) -> dict:
    """POST upload_all. Never logs Authorization, body, or file_token."""
    url = f"{OPEN_API}/drive/v1/medias/upload_all"
    path = "/drive/v1/medias/upload_all"
    last: dict = {"ok": False, "error": "no attempt"}
    for attempt in range(3):
        _throttle_write()
        t0 = time.perf_counter()
        try:
            token = _tenant_token()
            headers = {"Authorization": f"Bearer {token}"}
            form = {
                "file_name": file_name,
                "parent_type": "docx_image",
                "parent_node": block_id,
                "size": str(len(content)),
                "extra": json.dumps({"drive_route_token": drive_route_token}, ensure_ascii=False),
            }
            files = {"file": (file_name, content, "application/octet-stream")}
            resp = _session_obj().post(url, headers=headers, data=form, files=files, timeout=(2.5, 90))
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
                from wiki_ops import _token_cache, _token_lock

                with _token_lock:
                    _token_cache["token"] = None
                    _token_cache["expire_at"] = 0.0
                log.warning("phase feishu_api auth_error path=%s http=%s code=%s duration_ms=%s", path, http, code, ms)
                last = {"ok": False, "http": http, "code": code, "error": "auth failed", "duration_ms": ms}
                continue
            if http >= 400 or (code not in (None, 0)):
                return _api_error_payload(payload if isinstance(payload, dict) else {}, http, ms, path)
            data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
            file_token = (data or {}).get("file_token") or ""
            if not file_token:
                return {"ok": False, "error": "upload_all returned no file_token", "http": http, "duration_ms": ms}
            log.info(
                "phase media_upload_all parent_node=%s size=%s duration_ms=%s",
                id_prefix(block_id),
                len(content),
                ms,
            )
            return {"ok": True, "http": http, "code": 0, "file_token": file_token, "duration_ms": ms}
        except Exception as exc:
            ms = int((time.perf_counter() - t0) * 1000)
            last = {"ok": False, "error": type(exc).__name__, "duration_ms": ms}
            time.sleep(0.3 * (attempt + 1))
    return last


def _index_after(doc_id: str, parent_id: str, after_block_id: str) -> dict:
    pt = None
    index = None
    seen = 0
    for _ in range(20):
        res = api(
            "GET",
            f"/docx/v1/documents/{doc_id}/blocks/{parent_id}/children",
            page_size=500,
            page_token=pt,
        )
        if not res.get("ok"):
            return res
        data = res.get("data") or {}
        items = data.get("items") or []
        for b in items:
            if isinstance(b, dict) and b.get("block_id") == after_block_id:
                index = seen + 1
                break
            seen += 1
        if index is not None:
            break
        if not data.get("has_more"):
            break
        pt = data.get("page_token")
        if not pt:
            break
    if index is None:
        return {"ok": False, "error": "after_block_id not found under the parent block"}
    return {"ok": True, "index": index}


def insert_image(
    token: str | None = None,
    url: str | None = None,
    file_path: str | None = None,
    image_base64: str | None = None,
    file_name: str | None = None,
    parent_block_id: str | None = None,
    after_block_id: str | None = None,
    index: int | None = None,
    dry_run: bool = False,
) -> dict:
    """Insert a local image as a docx image block. dry_run validates without writing."""
    t0 = time.perf_counter()
    dry_run = as_bool(dry_run, False)
    tok = parse_token(token, url)
    if not tok:
        return {"ok": False, "error": "token or url required"}

    loaded = _load_image(file_path, image_base64, file_name)
    if not loaded.get("ok"):
        loaded["duration_ms"] = int((time.perf_counter() - t0) * 1000)
        return loaded
    content = loaded["content"]
    name = loaded["file_name"]
    size_bytes = loaded["size_bytes"]

    node = get_node(tok)
    obj_token = tok
    parent_node = ""
    meta: dict[str, Any] = {}
    if node.get("ok"):
        obj_token = node.get("obj_token") or tok
        parent_node = node.get("parent_node_token") or ""
        meta = {
            "title": node.get("title"),
            "node_token": node.get("node_token") or tok,
            "obj_token": obj_token,
            "parent_node_token": parent_node,
            "url": node.get("url"),
        }
        refused = _refuse_write(node.get("node_token") or tok, parent_node)
        if refused:
            refused["duration_ms"] = int((time.perf_counter() - t0) * 1000)
            return refused
    else:
        refused = _refuse_write(tok, None)
        if refused:
            refused["duration_ms"] = int((time.perf_counter() - t0) * 1000)
            return refused
        meta = {"node_token": tok, "obj_token": obj_token, "url": wiki_url(tok)}

    parent = (parent_block_id or "").strip() or obj_token
    insert_at: int | None
    if after_block_id:
        if dry_run:
            insert_at = None
        else:
            found = _index_after(obj_token, parent, str(after_block_id).strip())
            if not found.get("ok"):
                found["duration_ms"] = int((time.perf_counter() - t0) * 1000)
                return found
            insert_at = int(found["index"])
    elif index is None or index == "":
        insert_at = -1
    else:
        try:
            insert_at = int(index)
        except (TypeError, ValueError):
            return {"ok": False, "error": "index must be an integer", "duration_ms": int((time.perf_counter() - t0) * 1000)}

    if dry_run:
        log.info(
            "phase wiki_insert_image dry_run token=%s size=%s duration_ms=%s",
            id_prefix(meta.get("node_token") or tok),
            size_bytes,
            int((time.perf_counter() - t0) * 1000),
        )
        return {
            "ok": True,
            "dry_run": True,
            "would_write": True,
            "steps": [
                "create empty image block block_type=27",
                "POST /drive/v1/medias/upload_all parent_type=docx_image parent_node=block_id extra.drive_route_token",
                "PATCH replace_image file_token",
            ],
            **meta,
            "file_name": name,
            "size_bytes": size_bytes,
            "source": loaded.get("source"),
            "parent_block_id": parent,
            "after_block_id": (after_block_id or "") or None,
            "index": insert_at,
            "duration_ms": int((time.perf_counter() - t0) * 1000),
        }

    created = api(
        "POST",
        f"/docx/v1/documents/{obj_token}/blocks/{parent}/children",
        {"index": insert_at, "children": [{"block_type": 27, "image": {}}]},
        is_write=True,
        document_revision_id=-1,
    )
    if not created.get("ok"):
        created["step"] = "create_image_block"
        created["duration_ms"] = int((time.perf_counter() - t0) * 1000)
        return created
    children = (created.get("data") or {}).get("children") or []
    block = children[0] if children and isinstance(children[0], dict) else {}
    block_id = block.get("block_id") or ""
    if not block_id:
        return {
            "ok": False,
            "error": "create image block returned no block_id",
            "step": "create_image_block",
            "duration_ms": int((time.perf_counter() - t0) * 1000),
        }

    drive_route_token = obj_token
    uploaded = _upload_docx_image(block_id, name, content, drive_route_token)
    if not uploaded.get("ok") and meta.get("node_token") and meta["node_token"] != obj_token:
        log.info("phase media_upload_all retry with wiki node_token as drive_route_token")
        uploaded = _upload_docx_image(block_id, name, content, str(meta["node_token"]))
    if not uploaded.get("ok"):
        uploaded["step"] = "upload_all"
        uploaded["block_id"] = block_id
        uploaded["duration_ms"] = int((time.perf_counter() - t0) * 1000)
        return uploaded
    file_token = uploaded.get("file_token") or ""

    patched = api(
        "PATCH",
        f"/docx/v1/documents/{obj_token}/blocks/{block_id}",
        {"replace_image": {"token": file_token}},
        is_write=True,
        document_revision_id=-1,
    )
    if not patched.get("ok"):
        patched["step"] = "replace_image"
        patched["block_id"] = block_id
        patched["duration_ms"] = int((time.perf_counter() - t0) * 1000)
        return patched

    log.info(
        "phase wiki_insert_image token=%s block=%s size=%s duration_ms=%s",
        id_prefix(meta.get("node_token") or tok),
        id_prefix(block_id),
        size_bytes,
        int((time.perf_counter() - t0) * 1000),
    )
    return {
        "ok": True,
        "dry_run": False,
        **meta,
        "file_name": name,
        "size_bytes": size_bytes,
        "block_id": block_id,
        "file_token_prefix": id_prefix(file_token),
        "parent_block_id": parent,
        "index": insert_at,
        "duration_ms": int((time.perf_counter() - t0) * 1000),
    }
