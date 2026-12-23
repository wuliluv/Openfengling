"""分轨完成提示音的领取记录（#57）。

只回答“这次分轨完成能不能响一声”，不读写分轨任务账本（task.json 带指纹校验，
动它会影响防重复提交和扣费保护）。领取记录单独存一个小文件，同一个任务（任务号 +
请求号）跨窗口、重开软件都只批准一次。读写失败一律不批准：提示音只是附加体验，
宁可不响也不重复响，更不能影响分轨本身。
"""
import json
import os
from pathlib import Path
import re
import tempfile
import threading

_TASK_RE = re.compile(r"[0-9a-f]{16}")
_REQUEST_RE = re.compile(r"[0-9a-f]{12}")
_KEY_RE = re.compile(r"[0-9a-f]{16}:[0-9a-f]{12}")
LIMIT = 200
MAX_BYTES = 16384


class StemSoundClaims:
    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.Lock()

    def _read(self):
        try:
            if self.path.is_symlink() or self.path.stat().st_size > MAX_BYTES:
                return None
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except (OSError, ValueError, UnicodeError):
            return None
        items = data.get("claimed") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return None
        return [item for item in items if isinstance(item, str) and _KEY_RE.fullmatch(item)][-LIMIT:]

    def _write(self, items):
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent,
                                             prefix=".stem-sound-", delete=False) as out:
                temporary = Path(out.name)
                os.chmod(temporary, 0o600)
                json.dump({"version": 1, "claimed": items}, out)
                out.flush()
                os.fsync(out.fileno())
            os.replace(temporary, self.path)
            temporary = None
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass

    def claim(self, status, task_id, request_id):
        """后台当前任务确实是这一条且已完成，并且以前没批准过，才返回 True。"""
        if not (isinstance(task_id, str) and _TASK_RE.fullmatch(task_id)
                and isinstance(request_id, str) and _REQUEST_RE.fullmatch(request_id)):
            return False
        if (not isinstance(status, dict) or status.get("state") != "ready"
                or status.get("currentTaskId") != task_id or status.get("requestId") != request_id):
            return False
        key = task_id + ":" + request_id
        with self.lock:
            items = self._read()
            if items is None:
                # 记录读不出来时不知道以前响没响过：这次不批准，但重写一份新记录，
                # 免得一次损坏让以后的分轨都不再响。符号链接不碰。
                if not self.path.is_symlink():
                    try:
                        self._write([key])
                    except OSError:
                        pass
                return False
            if key in items:
                return False
            try:
                self._write((items + [key])[-LIMIT:])
            except OSError:
                return False
        return True
