"""Account-bound, local-only cleanup continuation. No credentials are stored."""
from __future__ import annotations

import json
from pathlib import Path

from cleanup_protocol import write


class CleanupCursor:
    MAX_SEEN = 100000

    def __init__(self, path, account, *, reset=False):
        self.path = Path(path)
        self.account = account
        if not account:
            raise RuntimeError("无法确认扫描账号，请重新连接。")
        data = {}
        if self.path.exists() and not reset:
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if not isinstance(data, dict) or data.get("account") != account or data.get("schema") != 1:
                    raise ValueError("invalid cursor")
                for key in ("seen", "historySeen"):
                    if not isinstance(data.get(key), list) or len(data[key]) > self.MAX_SEEN or any(
                            not isinstance(x, str) or not x or len(x) > 128 for x in data[key]):
                        raise ValueError("invalid ids")
                if (type(data.get("offset")) is not int or data["offset"] < 0
                        or not isinstance(data.get("pending"), dict) or len(data["pending"]) > 1000
                        or any(not isinstance(v, dict) or str(v.get("clipId")) != k for k, v in data["pending"].items())
                        or not isinstance(data.get("anchorId", ""), str)
                        or len(data.get("anchorId", "")) > 128
                        or type(data.get("deletedCount", 0)) is not int or data.get("deletedCount", 0) < 0
                        or type(data.get("feedComplete")) is not bool):
                    raise ValueError("invalid cursor fields")
            except (OSError, ValueError, TypeError) as exc:
                raise RuntimeError("扫描进度无法读取。请使用“从头重新扫描”，不会删除任何歌曲。") from exc
        self.data = data or {"schema": 1, "account": account, "seen": [], "historySeen": [],
                             "offset": 0, "feedComplete": False, "pending": {}}
        self.seen = set(self.data["seen"])
        self.history_seen = set(self.data["historySeen"])
        self.pending = self.data["pending"]
        if reset:
            self.save()

    @property
    def anchor(self):
        return self.data.get("anchorId") or (self.data["seen"][-1] if self.data["seen"] else "")

    def position(self, clip_id, offset):
        self.data["anchorId"] = clip_id
        self.data["offset"] = offset

    def save(self):
        write(self.path, self.data)

    def inspect(self, clip_id, offset=None, row=None, *, history=False):
        ids, key = (self.history_seen, "historySeen") if history else (self.seen, "seen")
        if clip_id not in ids:
            if len(ids) >= self.MAX_SEEN:
                raise RuntimeError("本轮扫描进度已到保护上限，请从头重新扫描。")
            ids.add(clip_id)
            self.data[key].append(clip_id)
        if offset is not None:
            self.position(clip_id, offset)
        if row is not None:
            self.pending[clip_id] = dict(row)

    def resolved(self, ids):
        for cid in ids:
            self.pending.pop(cid, None)
        self.save()

    def deleted(self, ids):
        # Offset is only a hint. The surviving anchor must be located again;
        # external edits/deletions fall back to a deduplicated read from page 0.
        gone = set(ids)
        anchor = self.anchor
        removed = len(gone & self.seen)
        self.data["deletedCount"] = int(self.data.get("deletedCount", 0)) + removed
        self.data["offset"] = max(0, self.data["offset"] - removed)
        self.data["seen"] = [x for x in self.data["seen"] if x not in gone]
        self.seen.difference_update(gone)
        if anchor in gone:
            self.data["anchorId"] = self.data["seen"][-1] if self.data["seen"] else ""
        for cid in gone:
            self.pending.pop(cid, None)
        self.save()

    def summary(self):
        return {"continuationAvailable": True, "cumulativeInspected": len(self.seen | self.history_seen) + int(self.data.get("deletedCount", 0)),
                "pendingCount": len(self.pending)}
