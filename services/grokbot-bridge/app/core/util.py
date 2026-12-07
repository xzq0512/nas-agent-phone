from __future__ import annotations

import json
from typing import Any


def attr(obj: Any, *path: str, default: Any = None) -> Any:
    cur = obj
    for key in path:
        if cur is None:
            return default
        if isinstance(cur, dict):
            cur = cur.get(key, default if key == path[-1] else None)
        else:
            cur = getattr(cur, key, default if key == path[-1] else None)
    return default if cur is None else cur


def to_dict(obj: Any) -> Any:
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, dict):
        return {k: to_dict(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_dict(x) for x in obj]
    if hasattr(obj, "__dict__"):
        data = {k: to_dict(v) for k, v in vars(obj).items() if not k.startswith("_")}
        if data:
            return data
    for method in ("to_dict", "to_map"):
        fn = getattr(obj, method, None)
        if callable(fn):
            try:
                return to_dict(fn())
            except Exception:
                pass
    return str(obj)


def parse_content(message_type: str, content: str) -> tuple[str, Any]:
    raw: Any = content or ""
    text = ""
    if not content:
        return text, raw
    try:
        raw = json.loads(content)
    except Exception:
        return str(content), content
    if isinstance(raw, dict):
        if "text" in raw and isinstance(raw["text"], str):
            text = raw["text"]
        elif message_type == "post" or "post" in raw or "title" in raw:
            text = _flatten_post(raw)
        elif "content" in raw and isinstance(raw["content"], str):
            text = raw["content"]
    return text, raw


def _flatten_post(raw: dict) -> str:
    parts: list[str] = []
    title = raw.get("title")
    if title:
        parts.append(str(title))
    post = raw.get("post") if isinstance(raw.get("post"), dict) else raw
    # post may be {zh_cn: {title, content: [[ {tag, text} ]]}}
    if isinstance(post, dict):
        for lang in ("zh_cn", "en_us", "ja_jp"):
            node = post.get(lang)
            if isinstance(node, dict):
                if node.get("title"):
                    parts.append(str(node["title"]))
                _walk_post(node.get("content"), parts)
                break
        else:
            _walk_post(post.get("content"), parts)
    return "\n".join(p for p in parts if p).strip()


def _walk_post(content: Any, parts: list[str]) -> None:
    if not content:
        return
    if isinstance(content, str):
        parts.append(content)
        return
    if isinstance(content, dict):
        if content.get("text"):
            parts.append(str(content["text"]))
        for v in content.values():
            if v is not content.get("text"):
                _walk_post(v, parts)
        return
    if isinstance(content, list):
        for item in content:
            _walk_post(item, parts)


def id_prefix(value: str | None, n: int = 6) -> str:
    value = value or ""
    if not value:
        return "-"
    return f"{value[:n]}…(len={len(value)})"
