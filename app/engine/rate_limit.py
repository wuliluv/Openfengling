"""只处理公开限流时间和安全事件，不接触登录信息或请求地址。"""
from __future__ import annotations

import math
import re
import time
from datetime import timezone
from email.utils import parsedate_to_datetime
from typing import Any, Dict


def parse_retry_after(value: Any, now: float | None = None) -> float:
    """读取 Retry-After 秒数或 HTTP 日期；无效、过去和非有限值返回 0。"""
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return 0.0
    text = str(value).strip()
    try:
        if re.fullmatch(r"\d+(?:\.\d+)?", text):
            seconds = float(text)
        else:
            when = parsedate_to_datetime(text)
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            current = time.time() if now is None else float(now)
            seconds = when.timestamp() - current
        return seconds if math.isfinite(seconds) and seconds > 0 else 0.0
    except (TypeError, ValueError, OverflowError):
        return 0.0


def normalize_rate_event(data: Any, now: float | None = None) -> Dict[str, Any]:
    """收窄子进程事件为固定安全结构。额外字段一律丢弃，非法事件不接收。"""
    if not isinstance(data, dict):
        return {}
    if (data.get("event") != "suno-rate-limit"
            or type(data.get("schema")) is not int or data["schema"] != 1
            or type(data.get("httpStatus")) is not int or data["httpStatus"] not in (409, 429)
            or type(data.get("retryAfterPresent")) is not bool
            or ("autoRetryScheduled" in data and type(data["autoRetryScheduled"]) is not bool)
            or data.get("waitSource") not in ("server", "client")
            or data.get("stage") not in ("upload", "processing", "service")):
        return {}
    deadline = data.get("retryAt")
    if isinstance(deadline, bool) or not isinstance(deadline, (int, float)):
        return {}
    try:
        deadline = float(deadline)
        if not math.isfinite(deadline) or deadline < 0:
            return {}
    except (TypeError, ValueError, OverflowError):
        return {}
    event = {
        "event": "suno-rate-limit", "schema": 1,
        "httpStatus": data["httpStatus"], "retryAt": deadline,
        "retryAfterPresent": data["retryAfterPresent"],
        "waitSource": data["waitSource"], "stage": data["stage"],
    }
    if "autoRetryScheduled" in data:
        event["autoRetryScheduled"] = data["autoRetryScheduled"]
    return event
