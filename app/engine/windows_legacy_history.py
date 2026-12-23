"""Local upload history for pre-v5 Windows editions.

Imported records are display data. Live upload journals and their retention,
recovery, and follow-up rules belong to the current application's history.
"""
from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import re
import stat
import threading
from typing import Any
from urllib.parse import urlsplit

import platform_compat as compat
from login_security import write_private_json
from suno_download import normalize_source_url


_MAX_BYTES = 16 * 1024 * 1024
_SCHEMA = 1
# Atomic publication adds a process id and random suffix to the archive name.
_ARCHIVE_WRITE_RESERVE = 64
_HISTORY_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_NONDISPLAY = re.compile(r"[\x00-\x1f\x7f\ud800-\udfff]")
_IMPORT_LOCK = threading.Lock()
_STATUS = {
    "success": "success",
    "succeeded": "success",
    "failed": "failed",
    "error": "failed",
    "running": "stopped",
    "stopped": "stopped",
    "cancelled": "stopped",
    "canceled": "stopped",
    "interrupted": "stopped",
}


def _local_path(path: Path) -> Path:
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts or str(path).startswith(("\\\\", "//")):
        raise ValueError("历史记录必须位于本机文件夹。")
    if compat.IS_WINDOWS:
        from ctypes import windll

        # A mapped network drive can look like a DOS path.
        if windll.kernel32.GetDriveTypeW(str(path.anchor)) == 4:
            raise ValueError("历史记录必须位于本机磁盘。")
    return path


def _check_directories(directory: Path, *, allow_missing: bool = False) -> None:
    for path in (*reversed(directory.parents), directory):
        try:
            info = path.lstat()
        except FileNotFoundError:
            if allow_missing:
                return
            raise
        if (not stat.S_ISDIR(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError("历史文件夹包含链接、重解析点或无效目录。")


def _stat_key(info: os.stat_result) -> tuple[int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _read_json(path: Path) -> Any:
    _check_directories(path.parent)
    fd = compat.os_open(path, os.O_RDONLY | compat.O_NOFOLLOW | compat.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_size > _MAX_BYTES:
            raise ValueError("历史记录不是可读取的普通文件，或文件过大。")
        raw = stream.read(_MAX_BYTES + 1)
        after = os.fstat(stream.fileno())
    _check_directories(path.parent)
    if len(raw) > _MAX_BYTES or _stat_key(before) != _stat_key(after) or _stat_key(after) != _stat_key(path.lstat()):
        raise ValueError("历史记录在读取时发生了变化，请关闭旧版软件后重试。")
    try:
        return json.loads(raw.decode("utf-8-sig"))
    except (ValueError, RecursionError):
        raise ValueError("历史记录格式无效。") from None


def _row_id(value: Any) -> str:
    if type(value) is int and value.bit_length() < 425:
        value = str(value)
    return value if isinstance(value, str) and _HISTORY_ID.fullmatch(value) else ""


def _text(value: Any, limit: int) -> str:
    return _NONDISPLAY.sub(" ", value[:limit]).strip() if isinstance(value, str) else ""


def _song_url(value: Any) -> str:
    if not isinstance(value, str) or len(value) > 2048:
        return ""
    path = urlsplit(normalize_source_url(value)).path.rstrip("/")
    if path.lower().startswith("/song/"):
        return "https://suno.com/song/" + path.rsplit("/", 1)[-1]
    return ""


def _safe_title(value: Any) -> str:
    title = _text(value, 512)
    normalized = title.replace("\\", "/")
    if normalized.startswith(("/", "~/")) or re.match(r"^[A-Za-z]:/", normalized):
        return normalized.rstrip("/").rsplit("/", 1)[-1]
    return title


def _display_rows(rows: list) -> list[dict]:
    clean = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        ident = _row_id(row.get("id"))
        if not ident or ident in seen:
            continue
        seen.add(ident)
        clean.append({
            "id": ident,
            "time": _text(row.get("time"), 64),
            "title": _safe_title(row.get("title")),
            "status": _STATUS.get(_text(row.get("status"), 32).lower(), "unknown"),
            "clipCount": int(bool(row.get("clipCount") or row.get("sourceCount") or row.get("audio"))),
            "songUrl": _song_url(row.get("songUrl")) or _song_url(row.get("url")),
            "accountLabel": _text(row.get("accountLabel"), 256) or _text(row.get("sunoAccountLabel"), 256),
            "legacyImported": True,
        })
    return clean


def read_legacy_history(archive_path: Path) -> list[dict]:
    """Read the migration archive. Missing archives are valid before migration."""
    path = compat.windows_io_path(_local_path(archive_path))
    try:
        data = _read_json(path)
    except FileNotFoundError:
        return []
    if (not isinstance(data, dict) or type(data.get("schema")) is not int
            or data["schema"] != _SCHEMA or not isinstance(data.get("items"), list)):
        raise ValueError("导入历史记录格式无效。")
    return _display_rows(data["items"])


def import_legacy_history(source_root: Path, archive_path: Path) -> int:
    """Import display rows from the selected legacy folder, without editing it.

    The native Windows instance owns migration. The process lock also keeps
    an explicit retry and a startup import from racing within that instance.
    """
    path = _local_path(archive_path)
    source = compat.windows_io_path(_local_path(source_root) / "upload_history.json")
    with _IMPORT_LOCK:
        archive = read_legacy_history(path)
        rows = _read_json(source)
        if not isinstance(rows, list):
            raise ValueError("旧版上传历史必须为记录列表。")
        existing = {row["id"] for row in archive}
        additions = [row for row in _display_rows(rows) if row["id"] not in existing]
        if additions:
            data = {"schema": _SCHEMA, "items": archive + additions}
            size = len(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8"))
            if size > _MAX_BYTES:
                raise ValueError("导入后会超出历史归档大小上限，已有记录与旧目录均已保留。")
            output = compat.windows_io_path(path, reserve=_ARCHIVE_WRITE_RESERVE)
            _check_directories(output.parent, allow_missing=True)
            write_private_json(output, data)
        return len(additions)


def _order_time(row: dict) -> float:
    try:
        return datetime.fromisoformat(_text(row.get("time"), 64)).timestamp()
    except (ValueError, OverflowError, OSError):
        return float("-inf")


def merge_legacy_history(current_items: list[dict], legacy_items: list[dict]) -> list[dict]:
    """Display both histories, retaining the active row for overlapping IDs."""
    current_ids = {_row_id(row.get("id")) for row in current_items}
    if not legacy_items:
        return list(current_items)
    combined = [*current_items, *(row for row in legacy_items if row["id"] not in current_ids)]
    return sorted(combined, key=_order_time, reverse=True)
