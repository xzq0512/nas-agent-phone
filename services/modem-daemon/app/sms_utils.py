"""SMS verification-code extraction and China Telecom SMSC advisory helpers."""
from __future__ import annotations

import re

_KEYWORD_RE = re.compile(
    r"验证码|校验码|动态码|认证码|安全码|确认码|登录码|激活码|一次性密码"
    r"|verification\s+code|verify\s+code|security\s+code"
    r"|one[-\s]*time\s+(?:password|code)|\botp\b|\bpasscode\b|\bcode\b",
    re.IGNORECASE,
)
_CANDIDATE_RE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z0-9]{4,8})(?![A-Za-z0-9])")
_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?\d[\d\s\-().]{6,}\d)(?!\d)")

CHINA_TELECOM_PLMNS = frozenset({"46003", "46005", "46011"})

# CDMA-era regional SMSC -> LTE gateway SMSC (China Telecom manyou.189.cn)
CHINA_TELECOM_SMSC_REPLACEMENTS: dict[str, str] = {
    "+8613334113200": "+316540942002",
    "+8613344181200": "+316540942001",
    "+8613334262200": "+316540942000",
}


def _overlaps(span: tuple[int, int], excluded: list[tuple[int, int]]) -> bool:
    s, e = span
    return any(s < ex_e and e > ex_s for ex_s, ex_e in excluded)


def extract_verification_code(text: str) -> str | None:
    """Extract an OTP/verification code from SMS text using keyword proximity scoring."""
    if not text:
        return None
    kw_spans = [m.span() for m in _KEYWORD_RE.finditer(text)]
    if not kw_spans:
        return None

    excluded: list[tuple[int, int]] = [m.span() for m in _URL_RE.finditer(text)]
    for m in _PHONE_RE.finditer(text):
        digits = sum(1 for ch in m.group(0) if ch.isdigit())
        if digits > 8:
            excluded.append(m.span())

    best_code: str | None = None
    best_score: int | None = None

    for m in _CANDIDATE_RE.finditer(text):
        span = m.span(1)
        if _overlaps(span, excluded):
            continue
        code = m.group(1)
        if not any(ch.isdigit() for ch in code):
            continue

        c_start, c_end = span
        best_prox: int | None = None
        for kw_start, kw_end in kw_spans:
            if c_start >= kw_end:
                gap = c_start - kw_end
                dir_score = 1000
            elif kw_start >= c_end:
                gap = kw_start - c_end
                dir_score = 900
            else:
                continue
            if gap <= 64:
                score = dir_score - gap * 10
                if best_prox is None or score > best_prox:
                    best_prox = score
        if best_prox is None:
            continue

        total = best_prox + (20 if code.isdigit() else 0) + (25 if len(code) == 6 else 0)
        if best_score is None or total > best_score:
            best_score = total
            best_code = code

    return best_code


def normalize_smsc(value: str | None) -> str | None:
    if not value:
        return None
    digits = "".join(ch for ch in value if ch.isdigit())
    if not digits:
        return None
    return f"+{digits}"


def parse_csca_response(lines: list[str]) -> str | None:
    for line in lines:
        m = re.match(r'^\+CSCA:\s*"?([^",]+)"?', line.strip())
        if m:
            return normalize_smsc(m.group(1))
    return None


def parse_cimi_response(lines: list[str]) -> str | None:
    for line in lines:
        s = line.strip()
        if re.fullmatch(r"\d{5,16}", s):
            return s
    return None


def advise_smsc(imsi: str | None, service_center: str | None) -> dict[str, str] | None:
    """Return an advisory dict if a China Telecom SIM uses a CDMA-era SMSC."""
    if not imsi or len(imsi) < 5 or imsi[:5] not in CHINA_TELECOM_PLMNS:
        return None
    current = normalize_smsc(service_center)
    if not current:
        return None
    recommended = CHINA_TELECOM_SMSC_REPLACEMENTS.get(current)
    if not recommended:
        return None
    return {
        "current": current,
        "recommended": recommended,
        "write_command": f'AT+CSCA="{recommended}",145',
        "reason": "china_telecom_cdma_smsc_on_lte",
    }
