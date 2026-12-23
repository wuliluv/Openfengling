"""上传冷却的本机证据。仅存账号摘要和白名单事件，不存登录凭据。"""
from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import platform_compat as compat
from platform_compat import fcntl
import re
import tempfile
import threading
import time
import uuid
from pathlib import Path

from rate_limit import normalize_rate_event


def account_key(subject: str) -> str:
    return hashlib.sha256(subject.encode("utf-8")).hexdigest() if subject else ""


class CooldownStore:
    """原子持久化，跨进程合并；写盘失败时本进程仍保留已经观察到的等待。"""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.lock = threading.RLock()
        self.fallback: dict[str, dict] = {}
        self.monotonic_deadlines: dict[str, tuple[float, int, float]] = {}

    @contextlib.contextmanager
    def _file_lock(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = compat.os_open(str(self.path) + ".lock", os.O_CREAT | os.O_RDWR | compat.O_NOFOLLOW, 0o600)
        try:
            compat.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def _read(self) -> dict:
        try:
            fd = compat.os_open(self.path, os.O_RDONLY | compat.O_NOFOLLOW)
            with os.fdopen(fd, "r", encoding="utf-8") as stream:
                raw = stream.read(512 * 1024 + 1)
            if len(raw) > 512 * 1024:
                return {}
            values = json.loads(raw)
            if not isinstance(values, dict):
                return {}
        except (OSError, ValueError):
            return {}
        result = {}
        for key, value in list(values.items())[:256]:
            if not re.fullmatch(r"[a-f0-9]{64}", str(key)) or not isinstance(value, dict):
                continue
            event = normalize_rate_event(value)
            if not event:
                continue
            # A persisted deadline is evidence of a cooldown, not a live retry.
            event.pop("autoRetryScheduled", None)
            support_id = str(value.get("supportId") or "")
            event["supportId"] = support_id if re.fullmatch(r"RL-[A-F0-9]{12}", support_id) else ""
            count = value.get("rateLimitCount", 1)
            event["rateLimitCount"] = max(1, min(count, 1000000)) if type(count) is int else 1
            event["resolved"] = value.get("resolved") is True
            result[key] = event
        return result

    def _write(self, values: dict) -> None:
        fd, temporary = tempfile.mkstemp(prefix=".cooldown-", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(values, stream, ensure_ascii=True, allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary)

    @staticmethod
    def _merge(values: dict, fallback: dict) -> dict:
        for key, event in fallback.items():
            previous = values.get(key, {})
            if (float(event["retryAt"]), event.get("rateLimitCount", 0)) >= (
                    float(previous.get("retryAt", 0)), previous.get("rateLimitCount", 0)):
                values[key] = event
        return values

    def record(self, key: str, incoming: dict) -> dict:
        event = normalize_rate_event(incoming)
        if not event or not re.fullmatch(r"[a-f0-9]{64}", str(key)):
            return {}
        event.pop("autoRetryScheduled", None)
        with self.lock:
            def update(values):
                previous = values.get(key, {})
                chosen = dict(previous if previous.get("retryAt", 0) > event["retryAt"] else event)
                chosen["rateLimitCount"] = min(int(previous.get("rateLimitCount", 0)) + 1, 1000000)
                chosen["supportId"] = str(previous.get("supportId") or ("RL-" + uuid.uuid4().hex[:12].upper()))
                chosen["resolved"] = False
                values[key] = chosen
                # 保留最近截止的 64 个账号，不写任何原始账号标识。
                return dict(sorted(values.items(), key=lambda row: row[1]["retryAt"], reverse=True)[:64]), chosen

            try:
                with self._file_lock():
                    values, chosen = update(self._merge(self._read(), self.fallback))
                    self._write(values)
                    self.fallback.pop(key, None)
            except OSError:
                values, chosen = update(self._merge(self._read(), self.fallback))
                self.fallback[key] = chosen
            return self._public(key, chosen)

    def _public(self, key: str, event: dict, now: float | None = None) -> dict:
        if not event:
            return {}
        # 显式 now 用于离线报告/时间夹具；运行路径同时守住已观察到的单调等待。
        # 重启后从持久化的日历截止恢复，不能把上次进程的单调时钟跨启动复用。
        live = now is None
        now = time.time() if live else now
        gap = max(0, event["retryAt"] - now)
        if live:
            mono = time.monotonic()
            previous = self.monotonic_deadlines.get(key)
            stamp = (event["retryAt"], event["rateLimitCount"])
            if previous is None or previous[:2] != stamp:
                deadline = max(mono + gap, previous[2] if previous else 0)
                self.monotonic_deadlines[key] = (*stamp, deadline)
            gap = max(gap, self.monotonic_deadlines[key][2] - mono)
        remaining = max(0, math.ceil(gap))
        return {
            "active": remaining > 0,
            "httpStatus": event["httpStatus"],
            "errorCode": "SERVICE_BUSY",
            "retryAt": event["retryAt"],
            "remainingSeconds": remaining,
            "retryAfterPresent": event["retryAfterPresent"],
            "waitSource": event["waitSource"],
            "stage": event["stage"],
            "rateLimitCount": event["rateLimitCount"],
            "supportId": event["supportId"],
            "serverNow": now,
            "resolved": event.get("resolved") is True,
        }

    def resolve_after_success(self, key: str) -> None:
        """成功后保留诊断证据，但不再提醒用户重传已经成功的歌曲。"""
        with self.lock:
            try:
                with self._file_lock():
                    values = self._merge(self._read(), self.fallback)
                    if key not in values or self._public(key, values[key])["active"]:
                        return
                    values[key]["resolved"] = True
                    self._write(values)
                    self.fallback.pop(key, None)
            except OSError:
                values = self._merge(self._read(), self.fallback)
                if key in values and not self._public(key, values[key])["active"]:
                    self.fallback[key] = {**values[key], "resolved": True}

    def snapshot(self, key: str, now: float | None = None) -> dict:
        if not key:
            return {}
        with self.lock:
            event = self._merge(self._read(), self.fallback).get(key, {})
            return self._public(key, event, now)
