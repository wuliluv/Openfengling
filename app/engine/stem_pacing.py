"""Durable, account-scoped pacing. No credentials, URLs or charged retries.

The owning collection holds its existing exclusive account-directory lease.
Unit-only orchestrators may omit this policy; StemRuntime always enables it.
"""
import json
import math
import os
import platform_compat as compat
from pathlib import Path
import re
import stat
import tempfile
import threading
import time
from email.utils import parsedate_to_datetime

from stem_jobs import JobError, storage_error

SUBMIT_INTERVAL = 3 * 60
# The client submission spacing is not the server's rate-limit recovery time.
RATE_LIMIT_BASE = 7 * 60
QUERY_INTERVAL = 15


def retry_after_seconds(value, now=None):
    """Parse only the standard header, never retain headers/response bodies."""
    if not isinstance(value, str) or len(value) > 128:
        return None
    try:
        value = value.strip()
        seconds = int(value) if value.isascii() and value.isdigit() else math.ceil(
            parsedate_to_datetime(value).timestamp() - (time.time() if now is None else now))
        return seconds if 0 <= seconds <= 31536000 else None
    except (ValueError, TypeError, OverflowError):
        return None


class StemPacing:
    def __init__(self, root, *, clock=time.time, monotonic=time.monotonic):
        self.path = Path(root) / "pacing.json"
        self.clock, self.monotonic = clock, monotonic
        self.lock = threading.RLock()
        self.data = {"version": 1, "submitUntil": 0, "queryUntil": 0,
                     "rateUntil": 0, "rateCount": 0, "owner": ""}
        fd = None
        try:
            fd = compat.os_open(self.path, os.O_RDONLY | compat.O_NOFOLLOW | compat.O_NONBLOCK)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > 4096:
                raise ValueError()
            data = json.loads(os.read(fd, 4097))
            if (not isinstance(data, dict) or set(data) != set(self.data) or data["version"] != 1
                    or any(type(data[k]) not in (int, float) or not math.isfinite(data[k]) or not 0 <= data[k] < 1e12
                           for k in ("submitUntil", "queryUntil", "rateUntil"))
                    or type(data["rateCount"]) is not int or not 0 <= data["rateCount"] <= 10
                    or not isinstance(data["owner"], str) or not re.fullmatch(r"(?:[0-9a-f]{12}|[0-9a-f]{32})?", data["owner"])):
                raise ValueError()
            self.data = data
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError):
            raise JobError("PACING_STATE", "分轨冷却记录暂不可读取，已停止新请求；请保留数据并复制排障信息，不要删除任务。") from None
        finally:
            if fd is not None:
                os.close(fd)
        self.deadlines = {k: monotonic() + max(0, self.data[k] - clock())
                          for k in ("submitUntil", "queryUntil", "rateUntil")}

    def _remaining(self, key):
        # Forward wall-clock changes must not prematurely release this process.
        return max(0, math.ceil(max(self.data[key] - self.clock(), self.deadlines[key] - self.monotonic())))

    def _extend(self, key, seconds):
        self.data[key] = max(self.data[key], self.clock() + seconds)
        self.deadlines[key] = max(self.deadlines[key], self.monotonic() + seconds)

    def _save(self):
        name = None
        try:
            fd, name = tempfile.mkstemp(prefix=".pacing-", dir=self.path.parent)
            with os.fdopen(fd, "w") as stream:
                json.dump(self.data, stream, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            # Windows：杀毒或索引短暂占用时短暂重试，总时长很短；Mac 只替换一次。
            compat.replace_retrying_sharing(name, self.path)
            compat.fsync_directory(self.path.parent)
        except OSError as error:
            raise storage_error(error) from None
        finally:
            if name is not None:
                try:
                    os.unlink(name)
                except FileNotFoundError:
                    pass

    def snapshot(self):
        with self.lock:
            rate = self._remaining("rateUntil")
            return {"submitCooldownSeconds": max(rate, self._remaining("submitUntil")),
                    "queryCooldownSeconds": max(rate, self._remaining("queryUntil")),
                    "rateLimitSeconds": rate, "submitIntervalSeconds": SUBMIT_INTERVAL}

    def check_submit(self, owner=None):
        with self.lock:
            remaining = max(self._remaining("rateUntil"),
                            0 if owner and owner == self.data["owner"] else self._remaining("submitUntil"))
            if remaining:
                raise JobError("STEM_COOLDOWN", f"分轨冷却中，还需等待 {remaining // 60:02d}:{remaining % 60:02d}。不会排队或自动提交下一首；原任务和下载结果保留。")

    def reserve_submit(self, owner, *, renew=False):
        with self.lock:
            self.check_submit(owner)
            if owner != self.data["owner"] or renew:
                self.data["owner"] = owner
                self._extend("submitUntil", SUBMIT_INTERVAL)
                self._save()  # Must finish before a charged request/official click.

    def check_query(self):
        with self.lock:
            seconds = self.snapshot()["queryCooldownSeconds"]
            if seconds:
                raise JobError("STEM_QUERY_WAIT", f"查询保护中，还需等待 {seconds // 60:02d}:{seconds % 60:02d}。这不表示分轨失败，Suno 可能仍在处理或已经完成；请等待取回原任务，不要重新分离。")

    def reserve_query(self):
        with self.lock:
            self.check_query()
            self._extend("queryUntil", QUERY_INTERVAL)
            self._save()

    def delay_query(self, seconds):
        """Extend the account read gate without authorizing a submission."""
        with self.lock:
            self._extend("queryUntil", seconds)
            self._save()

    def limited(self, error):
        if getattr(error, "code", None) != "SUNO_RATE_LIMIT":
            return
        with self.lock:
            self.data["rateCount"] = min(10, self.data["rateCount"] + 1)
            delay = max(min(3600, RATE_LIMIT_BASE * 2 ** (self.data["rateCount"] - 1)),
                        getattr(error, "retry_after", None) or 0)
            self._extend("rateUntil", delay)
            self._save()

    def queried(self):
        with self.lock:
            if self.data["rateCount"]:
                self.data["rateCount"] = 0
                self._save()
