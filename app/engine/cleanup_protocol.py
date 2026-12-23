"""Cleanup-only control and redacted status; never stores credentials."""
from __future__ import annotations

import base64
import json
import os
import platform_compat as compat
from pathlib import Path
import time
import uuid

from upload_cooldown import account_key

SCAN_TTL = 30 * 60
BATCH_LIMIT = 1000  # Scan/confirmation-list cap; not the size of a destructive request.
DELETE_BATCH_SIZE = 20
REQUEST_INTERVAL = 1.0
BATCH_PAUSE = 10.0
RATE_LIMIT_FALLBACK = 5 * 60
MESSAGES = {
    "complete": "本次处理已结束。",
    "cancelled": "已停止后续操作；已经完成的清理不会撤回。",
    "account_changed": "Suno 账号已切换或退出，已停止；请连接目标账号后重新扫描。",
    "login_expired": "Suno 登录已失效，已停止；请重新连接同一个账号再扫描。",
    "access_denied": "Suno 拒绝了请求（403），已停止；请检查网页是否可用，仍失败时复制排障信息。",
    "rate_limited": "Suno 暂时限制了请求（429 或明确的限流响应），已停止；不要连续重试。",
    "request_failed": "网络或服务响应异常，已停止；未确认的结果已保留，请恢复连接后重新扫描。",
    "invalid_response": "服务返回的信息不完整，无法确认结果；请稍后重新扫描。",
}


class CleanupStopped(RuntimeError):
    def __init__(self, reason):
        self.cleanup_reason = reason
        super().__init__(MESSAGES.get(reason, MESSAGES["request_failed"]))


def token_account(data):
    if not isinstance(data, dict) or not data.get("token"):
        return ""
    subject = str(data.get("accountSubject") or "")
    if not subject:
        try:
            part = str(data["token"]).split(".")[1]
            subject = str(json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))).get("sub") or "")
        except (ValueError, KeyError, IndexError):
            return ""
    return account_key(subject)


def read(path):
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def write(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with os.fdopen(compat.os_open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def validate_scan(data, account, instance, scan_id):
    try:
        age = time.time() - float(data.get("scannedAt", 0))
    except (TypeError, ValueError):
        age = SCAN_TTL + 1
    if (not account or data.get("accountKey") != account or data.get("instanceId") != instance
            or not scan_id or data.get("scanId") != scan_id or not 0 <= age <= SCAN_TTL):
        raise RuntimeError("扫描名单已失效、账号已切换或页面结果已过期，请重新扫描后再清理。")
    if len(data.get("clips") or []) > BATCH_LIMIT:
        raise RuntimeError(f"本次名单超过 {BATCH_LIMIT} 条，请重新扫描；每次最多清理 {BATCH_LIMIT} 条。")


class CleanupControl:
    def __init__(self, control_path, progress_path, token_path):
        self.control_path = Path(control_path)
        self.progress_path = Path(progress_path)
        self.token_path = Path(token_path)
        self.initial = read(self.control_path)
        self.account = self.initial.get("accountKey")
        self.retry_after = 0
        self.next_request = 0.0

    def check(self):
        control = read(self.control_path)
        if not control or control.get("jobId") != self.initial.get("jobId") or control.get("cancelled"):
            raise CleanupStopped("cancelled")
        if not self.account or token_account(read(self.token_path)) != self.account:
            raise CleanupStopped("account_changed")

    def progress(self, stage, current, total=0, **counts):
        allowed = {key: int(value) for key, value in counts.items() if key in {"deleted", "remaining", "reviewTotal", "batch", "batches", "waitSeconds"}}
        write(self.progress_path, {"stage": stage, "current": int(current), "total": int(total),
                                  "updatedAt": time.time(), "retryAfterSeconds": self.retry_after, **allowed})

    def wait(self, seconds, *, stage=None, current=0, total=0, **counts):
        deadline = time.monotonic() + max(0, seconds)
        while True:
            self.check()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            if stage:
                self.progress(stage, current, total, waitSeconds=int(remaining) + 1, **counts)
            time.sleep(min(0.25, remaining))

    def before_request(self):
        self.wait(max(0, self.next_request - time.monotonic()))
        self.next_request = time.monotonic() + REQUEST_INTERVAL


def checkpoint(client, stage, current, total=0, **counts):
    control = getattr(client, "cleanup_control", None)
    if control is not None:
        control.check()
        control.progress(stage, current, total, **counts)
