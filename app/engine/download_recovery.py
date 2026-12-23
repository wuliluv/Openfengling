"""Local, bounded crash hints. Never replay a job or persist account/link data."""
import json
import os
import platform_compat as compat
from pathlib import Path
import re
import stat
import tempfile
import threading


class DownloadRecovery:
    def __init__(self, path=None):
        self.path = Path(path) if path is not None else None
        self._lock = threading.Lock()
        self._record = {}
        self._prior = ""
        self._warning = ""
        self._blocked = False
        if self.path is None:
            return
        try:
            fd = compat.os_open(self.path, os.O_RDONLY | compat.O_NOFOLLOW | compat.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or not compat.owned_by_current_user(info):
                    raise ValueError("unsafe record")
                raw = stream.read(16385)
            if len(raw) > 16384:
                raise ValueError("large record")
            record = json.loads(raw)
            if not self._valid(record):
                raise ValueError("invalid record")
            rows = list(record["items"].values())
            saved = rows.count("succeeded")
            pending = rows.count("unconfirmed")
            if pending:
                self._prior = (f"上次下载记录：已确认保存 {saved} 首，另有 {pending} 首结果未确认。"
                               "请先检查保存文件夹，避免重复下载；软件不会自动重下。")
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, RecursionError):
            self._blocked = True
            self._warning = "上次下载恢复记录无法读取；已有歌曲不受影响，请先检查保存文件夹。"

    @staticmethod
    def _valid(record):
        ident = lambda value: isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value)
        return (isinstance(record, dict) and record.get("schema") == 1
                and ident(record.get("batchId")) and isinstance(record.get("items"), dict)
                and 1 <= len(record["items"]) <= 10
                and all(ident(key) and value in ("unconfirmed", "succeeded", "failed", "cancelled")
                        for key, value in record["items"].items()))

    def notice(self):
        with self._lock:
            return " ".join(filter(None, (self._prior, self._warning)))

    def begin(self, batch_id, item_ids):
        with self._lock:
            self._record = {"schema": 1, "batchId": batch_id,
                            "items": {key: "unconfirmed" for key in item_ids}}
            if not self._valid(self._record):
                raise ValueError("invalid batch")
            self._prior = ""
            self._save()

    def update(self, batch_id, item_id, status):
        with self._lock:
            if (self._record.get("batchId") != batch_id
                    or item_id not in self._record.get("items", {})
                    or status not in ("unconfirmed", "succeeded", "failed", "cancelled")):
                return
            self._record["items"][item_id] = status
            self._save()

    def _save(self):
        if self.path is None or self._blocked:
            return
        temporary = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.path.is_symlink():
                raise OSError("unsafe record")
            fd, name = tempfile.mkstemp(prefix=".download-recovery-", dir=self.path.parent)
            temporary = Path(name)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(self._record, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            self._warning = ""
        except OSError:
            self._warning = "下载恢复记录暂时无法保存；下载本身不受影响，退出前请确认每首歌曲的结果。"
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
