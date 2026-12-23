"""Experimental stem contracts and safe local export; not enabled in releases.

No credentials, account discovery or implicit remote submissions live here.
The live generation adapter remains gated on interactive verification support.
"""
from __future__ import annotations

import hashlib
import math
import os
from pathlib import Path
import platform_compat as compat
import re
import subprocess
import tempfile
import urllib.parse
import uuid
import zipfile


MAX_ARCHIVE_BYTES = 160 * 1024 * 1024
MAX_TRACK_BYTES = 80 * 1024 * 1024
UUID_RE = re.compile(r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
ROLES = {"extract": "人声（主唱）", "remove": "伴奏（去主唱）"}
MESSAGES = {
    "INVALID_LINK": "未能识别有效的 Suno 歌曲编号，请重新复制歌曲链接。",
    "INVALID_RESULT": "分离结果不完整或身份不匹配，不能把它当作成功结果保存。",
    "NOT_READY": "Suno 还没有完成两条音轨，请稍后查看，不要重复分离。",
    "BUSY": "这首歌已提交过。请先查询原任务，避免重复消耗积分。",
    "ACCOUNT_CHANGED": "Suno 账号已变化，请切回提交时的账号后再查询。",
    "SUBMISSION_UNKNOWN": "没有收到明确回执，Suno 可能已经扣除积分。请先在 Suno 查看，暂不自动重试。",
    "NO_ADAPTER": "一键分离的接入尚未验收；当前验证版只读取已完成的官方分离结果。",
    "STATE_FAILED": "无法安全记录分离任务，已停止提交，请检查本机空间和权限。",
    "INVALID_ARCHIVE": "结果压缩包不符合本次两轨分离记录，未导入。",
    "INVALID_FORMAT": "请选择 MP3 或 WAV 格式。",
    "INVALID_AUDIO": "音轨解码或完整时长校验未通过，未报告保存成功。",
    "SAVE_FAILED": "保存失败。请检查文件夹、磁盘空间和权限；不会改存其他位置。",
}


class StemError(Exception):
    def __init__(self, code):
        self.code = code if code in MESSAGES else "INVALID_RESULT"
        super().__init__(MESSAGES[self.code])


def song_id(url):
    try:
        p = urllib.parse.urlsplit(str(url).strip())
        parts = p.path.rstrip("/").split("/")
        if (p.scheme != "https" or p.hostname not in {"suno.com", "www.suno.com"}
                or p.username or p.password or p.port not in {None, 443}
                or len(parts) != 3 or parts[1] != "song" or not UUID_RE.fullmatch(parts[2])):
            raise ValueError()
        return parts[2]
    except (TypeError, ValueError):
        raise StemError("INVALID_LINK") from None


def validate_pair(clips, expected_ids):
    """Require IDs from a verified receipt as well as per-track metadata.

    Matching two roles alone cannot prove that results belong to the same job.
    The caller must obtain expected_ids from one verified official receipt.
    """
    if (not isinstance(clips, list) or len(clips) != 2
            or not isinstance(expected_ids, (list, tuple, set)) or len(expected_ids) != 2
            or any(not isinstance(i, str) or not UUID_RE.fullmatch(i) for i in expected_ids)
            or len(set(expected_ids)) != 2):
        raise StemError("INVALID_RESULT")
    if any(not isinstance(c, dict) for c in clips) or {c.get("id") for c in clips if isinstance(c.get("id"), str)} != set(expected_ids):
        raise StemError("INVALID_RESULT")
    result = {}
    for clip in clips:
        if not isinstance(clip, dict) or not UUID_RE.fullmatch(str(clip.get("id", ""))):
            raise StemError("INVALID_RESULT")
        m = clip.get("metadata")
        if not isinstance(m, dict) or m.get("task") != "gen_stem":
            raise StemError("INVALID_RESULT")
        role = m.get("stem_task")
        if not isinstance(role, str) or role not in ROLES or role in result or m.get("stem_type_group_name") != "Lead Vocal":
            raise StemError("INVALID_RESULT")
        duration = m.get("duration")
        if isinstance(duration, bool) or not isinstance(duration, (int, float)) or not math.isfinite(duration) or not 0 < duration <= 720:
            raise StemError("INVALID_RESULT")
        if clip.get("status") != "complete":
            raise StemError("NOT_READY")
        result[role] = {"id": clip["id"], "duration": float(duration), "label": ROLES[role]}
    if result["extract"]["id"] == result["remove"]["id"] or abs(result["extract"]["duration"] - result["remove"]["duration"]) > 1:
        raise StemError("INVALID_RESULT")
    return result


def export_pair(archive, destination, *, ffmpeg, duration, members, format="mp3"):
    """Import exactly two already-authorized official outputs and normalize VBR.

    ``members`` must be supplied from the verified same-task UI/adapter mapping;
    filenames alone do NOT identify a complement. No arbitrary ZIP extraction.
    Returns only files whose full decode matches the remote expected duration.
    """
    if not isinstance(format, str) or format not in {"mp3", "wav"}:
        raise StemError("INVALID_FORMAT")
    if (not isinstance(duration, (int, float)) or isinstance(duration, bool)
            or not math.isfinite(duration) or not 0 < duration <= 720
            or not isinstance(members, dict) or set(members) != set(ROLES)
            or any(not isinstance(v, str) for v in members.values()) or len(set(members.values())) != 2):
        raise StemError("INVALID_RESULT")
    published_paths = []
    try:
        dest, archive = Path(destination), Path(archive)
        if not dest.is_absolute() or not dest.is_dir():
            raise StemError("SAVE_FAILED")
        if archive.stat().st_size > MAX_ARCHIVE_BYTES:
            raise StemError("INVALID_ARCHIVE")
        with zipfile.ZipFile(archive) as zf, tempfile.TemporaryDirectory(prefix=".fengling-stems-", dir=dest) as td:
            entries = zf.infolist()
            if len(entries) != 2 or {e.filename for e in entries} != set(members.values()):
                raise StemError("INVALID_ARCHIVE")
            prepared = []
            for role in ROLES:
                info = zf.getinfo(members[role])
                if (info.is_dir() or info.flag_bits & 1 or not 0 < info.file_size <= MAX_TRACK_BYTES
                        or not info.filename.lower().endswith(".mp3")
                        or "/" in info.filename or "\\" in info.filename
                        or (info.external_attr >> 16) & 0o170000 == 0o120000):
                    raise StemError("INVALID_ARCHIVE")
                source = Path(td) / (role + "-input.mp3")
                with zf.open(info) as src, source.open("xb") as dst:
                    size = 0
                    while chunk := src.read(1024 * 1024):
                        size += len(chunk)
                        if size > MAX_TRACK_BYTES:
                            raise StemError("INVALID_ARCHIVE")
                        dst.write(chunk)
                out = Path(td) / (role + "." + format)
                args = [str(ffmpeg), "-nostdin", "-v", "error", "-xerror", "-protocol_whitelist", "file,pipe",
                        "-f", "mp3", "-i", str(source), "-map", "0:a:0", "-vn", "-map_metadata", "-1"]
                args += (["-c:a", "copy", "-write_xing", "1"] if format == "mp3" else ["-c:a", "pcm_s16le"])
                result = subprocess.run(args + [str(out)], capture_output=True, timeout=120, **compat.no_window_kwargs())
                if result.returncode or not out.is_file() or out.stat().st_size > 250 * 1024 * 1024:
                    raise StemError("INVALID_AUDIO")
                check = subprocess.run([str(ffmpeg), "-nostdin", "-v", "error", "-xerror", "-protocol_whitelist", "file,pipe",
                                        "-i", str(out), "-progress", "pipe:1", "-f", "null", "-"], capture_output=True, timeout=120,
                                       **compat.no_window_kwargs())
                times = re.findall(rb"out_time_us=(\d+)", check.stdout)
                seconds = int(times[-1]) / 1_000_000 if times else 0
                if check.returncode or not seconds or abs(seconds - duration) > 1:
                    raise StemError("INVALID_AUDIO")
                prepared.append((role, out, seconds))
            # Both tracks are fully validated before publishing either file.
            pair_id = uuid.uuid4().hex[:10]
            published = []
            for role, out, seconds in prepared:
                target = dest / (ROLES[role] + "-" + pair_id + "." + format)
                os.link(out, target)  # atomic, no-clobber; temp and dest share filesystem
                published_paths.append((target, target.stat().st_ino))
                published.append({"role": role, "label": ROLES[role], "path": str(target), "duration": seconds,
                                  "sha256": hashlib.sha256(target.read_bytes()).hexdigest()})
            return published
    except StemError:
        raise
    except zipfile.BadZipFile:
        raise StemError("INVALID_ARCHIVE") from None
    except (OSError, TypeError, ValueError, RuntimeError, subprocess.SubprocessError):
        # Only remove files created by this attempt; never overwrite/delete a
        # preexisting file. A failure is never described as a successful pair.
        for path, inode in published_paths:
            try:
                if path.stat().st_ino == inode:
                    path.unlink()
            except OSError:
                pass
        raise StemError("SAVE_FAILED") from None
