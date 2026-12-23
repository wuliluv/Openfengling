"""Local session selection only; authenticity is still checked by Suno.

Never log claims or tokens. Ambiguous accounts require explicit reconnection.
"""
from __future__ import annotations
import base64
import json
import math
import re
import time

MIN_TTL_SECONDS = 30
USER_ID = "suno.com/claims/user_id"
VISITOR = "suno.com/claims/visitor"


def claims(token: str) -> dict:
    if not isinstance(token, str) or not 1 <= len(token) <= 8192:
        return {}
    if not re.fullmatch(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", token):
        return {}
    try:
        part = token.split(".")[1]
        value = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        return value if isinstance(value, dict) else {}
    except (ValueError, TypeError, UnicodeError):
        return {}


def subject(value: dict) -> str:
    if value.get(VISITOR) is True:
        return ""
    candidate = value.get(USER_ID) if USER_ID in value else value.get("sub")
    return candidate.strip() if isinstance(candidate, str) else ""


def numeric_date(value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    try:
        return float(value) if math.isfinite(value) else 0.0
    except OverflowError:
        return 0.0


def validate(token: str, min_ttl_seconds: int = MIN_TTL_SECONDS, *, now=None) -> tuple[bool, str]:
    if not isinstance(token, str) or not 80 <= len(token) <= 8192:
        return False, "登录状态长度无效，请重新连接。"
    value = claims(token)
    if not value:
        return False, "未读到有效登录状态，请在 Suno 网页完成登录后重试。"
    if not subject(value):
        return False, "当前是访客状态或缺少账号标识，请先登录 Suno 账号。"
    clock = time.time() if now is None else now
    if numeric_date(value.get("exp")) <= clock + max(0, min_ttl_seconds):
        return False, "登录状态已过期或即将过期，请刷新 Suno 页面后重新连接。"
    for key in ("nbf", "iat"):
        if key in value and (not numeric_date(value[key]) or numeric_date(value[key]) > clock + 60):
            return False, "登录状态时间异常，请检查电脑时间并刷新 Suno 页面。"
    return True, ""


def select(tokens, *, now=None) -> str:
    valid = [(token, claims(token)) for token in set(tokens) if validate(token, now=now)[0]]
    if len({subject(value) for _, value in valid}) != 1:
        return ""
    return max(valid, key=lambda item: (numeric_date(item[1].get("iat")), numeric_date(item[1].get("exp"))))[0]


def advances(candidate: str, previous: str, *, now=None) -> bool:
    """A different token alone is not proof of renewal.

    Compare only validated same-account timestamps, never token text order.
    When either provider omits iat, expiry is the common comparable field.
    This is local ordering, not signature/authenticity verification.
    """
    if candidate == previous or not validate(candidate, now=now)[0]:
        return False
    new, old = claims(candidate), claims(previous)
    if subject(old) and subject(new) != subject(old):
        return False
    if not validate(previous, now=now)[0]:
        return True
    new_iat, old_iat = numeric_date(new.get("iat")), numeric_date(old.get("iat"))
    if new_iat and old_iat and new_iat != old_iat:
        return new_iat > old_iat
    return numeric_date(new.get("exp")) > numeric_date(old.get("exp"))
