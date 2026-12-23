#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

import argparse
try:
    import audioop  # Python < 3.13 自带；3.13 起被移除，走下方纯 Python 兜底
except Exception:
    audioop = None
import base64
import copy
import contextlib
import platform_compat as compat
from platform_compat import fcntl
import io
import json
import math
import mimetypes
import os
import pathlib
import random
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import wave
from concurrent.futures import ThreadPoolExecutor, wait as cf_wait, FIRST_COMPLETED
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

# [移植自2.3.2] numpy 用于 RMS 包络 + percentile-80 偏晚静点切片、切碎重切找静点。
# 运行时（.venv）已装 numpy；缺失时相关手法自动回退到纯 Python 逻辑，不影响模块加载。
try:
    import numpy as np  # noqa
except Exception:
    np = None

# 朋友 Win 3.1 使用 requests.Session 复用 Studio API 的 HTTPS 连接。
# Mac 旧版每次 urllib.urlopen 都重建连接，整曲实测已出现 SSL
# handshake timeout。发布环境优先走 Session，老包未带 requests 时仍可回退。
try:
    import requests  # type: ignore
except Exception:
    requests = None  # type: ignore

try:
    import remote_cut_client
except Exception:
    # remote_cut_client 依赖 NumPy。正式 4X+10 秒通路不使用远端/智能切点，
    # 因此旧 macOS 上 NumPy 原生扩展不可加载时也必须允许后端正常启动。
    remote_cut_client = None  # type: ignore


API = "https://studio-api-prod.suno.com"
# 与 web_app.py 的 APP_NAME 保持一致；正常运行时由 web_app 通过 SUNO_APP_ROOT 注入，
# 这里的兜底仅用于单独调试。曾用名「金银 Studio」——若当前目录不存在但旧目录存在，回退读旧目录避免历史断裂。
def _default_app_root() -> pathlib.Path:
    base = compat.app_data_base("风聆Studio").parent
    current = base / "风聆Studio"
    if current.exists():
        return current
    for legacy in ("金银 Studio", "金木火音乐", "金木火"):
        if (base / legacy).exists():
            return base / legacy
    return current


APP_ROOT = pathlib.Path(os.environ.get("SUNO_APP_ROOT") or _default_app_root()).expanduser()
TOKEN_FILE = pathlib.Path(
    os.environ.get("SUNO_TOKEN_FILE") or APP_ROOT / "evidence/network/current_browser_token.json"
).expanduser()
_CLEANUP_EVIDENCE_LOCK = threading.Lock()

# ── 防破解守卫（多点校验）──────────────────────────────────────────────────
# 本目录即 engine/，确保能 import 到 license_guard / build_config。
_ENGINE_DIR = str(pathlib.Path(__file__).resolve().parent)
if _ENGINE_DIR not in sys.path:
    sys.path.insert(0, _ENGINE_DIR)
from rate_limit import normalize_rate_event, parse_retry_after  # noqa: E402
import cleanup_protocol  # noqa: E402
import manual_upgrade  # noqa: E402
import suno_session  # noqa: E402
# license_client 靠环境变量找服务器地址，import 前设好默认值（与 web_app 一致）。
try:
    import channel_config  # noqa: E402
    channel_config.apply_environment()
except Exception:
    pass
try:
    import license_guard  # noqa: E402
except Exception:
    license_guard = None  # type: ignore


def _guard(check_name: str) -> None:
    """统一调 license_guard.check_xxx()。guard 缺失或抛异常都不影响主流程
    （软模式失败在 guard 内部只 log；硬模式才会 raise SystemExit 冒泡终止）。"""
    if license_guard is None:
        return
    try:
        getattr(license_guard, check_name)()
    except SystemExit:
        raise            # 硬模式：让它终止进程
    except Exception:
        pass             # 其它异常绝不拦死主流程
TEMPLATE_FILE = pathlib.Path(__file__).resolve().parent / "evidence/studio_blank_state_template.json"


def log(message: str) -> None:
    print(message, flush=True)


def status_text(value: Any) -> str:
    raw = str(value or "").strip()
    return {
        "complete": "已完成",
        "completed": "已完成",
        "error": "失败",
        "failed": "失败",
        "blocked": "被拦截",
        "rejected": "被拒绝",
        "processing": "处理中",
        "pending": "等待中",
        "running": "运行中",
        "queued": "排队中",
    }.get(raw.lower(), raw or "未知")


def read_json(path: pathlib.Path, default: Any = None) -> Any:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except Exception:
        return default
    try:
        return json.loads(text)
    except Exception:
        # 并发写入可能把多段 JSON 拼在一起（如 token 文件被扩展高频重写时的竞态）：
        # 退而求其次，取文件里第一个完整的 JSON 对象。
        try:
            obj, _ = json.JSONDecoder().raw_decode(text.lstrip("﻿ \t\r\n"))
            return obj
        except Exception:
            return default


def write_json(path: pathlib.Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


@contextlib.contextmanager
def _cleanup_evidence_file_lock(evidence_file: pathlib.Path):
    """跨进程串行化长期索引的读-改-写。

    新旧 App 短时并存时可能由两个 Python 进程同时记录素材。
    单靠 threading.Lock 只能管住当前进程，不能防止另一进程丢更新。
    """
    evidence_file.parent.mkdir(parents=True, exist_ok=True)
    lock_file = evidence_file.with_name(f".{evidence_file.name}.lock")
    flags = os.O_RDWR | os.O_CREAT | compat.O_NOFOLLOW
    fd = compat.os_open(lock_file, flags, 0o600)
    try:
        with os.fdopen(fd, "a+", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def _read_cleanup_evidence_strict(evidence_file: pathlib.Path) -> List[Dict[str, Any]]:
    """严格读取长期索引；已存文件损坏时必须停下，不得覆盖。"""
    if not evidence_file.exists():
        return []
    try:
        raw = json.loads(evidence_file.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        raise RuntimeError("线上临时记录索引损坏，本次未修改或删除任何记录。") from exc
    if not isinstance(raw, dict) or not isinstance(raw.get("clips"), list):
        raise RuntimeError("线上临时记录索引格式异常，本次未修改或删除任何记录。")
    rows: List[Dict[str, Any]] = []
    for item in raw["clips"]:
        if not isinstance(item, dict) or not str(item.get("clipId") or "").strip():
            raise RuntimeError("线上临时记录索引内容异常，本次未修改或删除任何记录。")
        rows.append(dict(item))
    return rows


def _trim_cleanup_evidence_rows(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """保留历史证据；只在服务端回收状态已核验后移除，不按条数静默丢弃。"""
    return [dict(item) for item in rows]


def _write_cleanup_evidence(evidence_file: pathlib.Path, rows: List[Dict[str, Any]]) -> None:
    """使用唯一临时文件 + fsync + replace 原子封存长期索引。"""
    evidence_file.parent.mkdir(parents=True, exist_ok=True)
    temporary = evidence_file.with_name(
        f".{evidence_file.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    )
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | compat.O_NOFOLLOW
    fd = compat.os_open(temporary, flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(
                {"version": 1, "clips": _trim_cleanup_evidence_rows(rows)},
                handle,
                ensure_ascii=False,
                indent=2,
            )
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, evidence_file)
        try:
            os.chmod(evidence_file, 0o600)
        except OSError:
            pass
    finally:
        try:
            temporary.unlink()
        except OSError:
            pass


def _local_download_error_code(exc: BaseException) -> str:
    """把可选本地下载失败收敛成稳定、无敏感信息的内部错误码。"""
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP_{int(exc.code)}"
    if isinstance(exc, TimeoutError):
        return "TIMEOUT"
    if isinstance(exc, OSError):
        return "LOCAL_IO"
    return type(exc).__name__.upper()[:48] or "DOWNLOAD_FAILED"


class _WindowsCopyFailed(Exception):
    """Only a public, bounded download code may reach the success summary."""


def _save_windows_render_mp3(summary, rid, media_url, partial, timeout_seconds):
    """Use the normal verified download/conversion path for this exact render."""
    import tempfile
    import suno_download
    from suno_download_jobs import DownloadManager

    song = f"https://suno.com/song/{rid}"
    if summary.get("renderId") != rid or summary.get("status") != "complete":
        raise _WindowsCopyFailed("RESULT_MISMATCH")

    def fetch(url, **options):
        if summary.get("songUrl") == song and summary.get("libraryExportStatus") == "confirmed":
            result = suno_download.download(url, **options)
            if result.get("song_id") != rid:
                raise _WindowsCopyFailed("RESULT_MISMATCH")
            return result
        # No confirmed song page: only the media actually returned by Suno.
        return suno_download.download_completed_result(
            rid, media_url, cancel_event=options["cancel_event"], on_progress=options["on_progress"])

    done = threading.Event()
    with tempfile.TemporaryDirectory(prefix="fl-mp3-", dir=partial.parent) as tmp:
        root = pathlib.Path(tmp)
        manager = DownloadManager(root, root, find_ffmpeg, downloader=fetch,
                                  completion_callback=lambda _status: done.set())
        try:
            started = manager.start(song, "mp3")
            if started.get("ok") and not done.wait(max(1.0, float(timeout_seconds))):
                raise TimeoutError()
        finally:
            manager.shutdown()
        state = manager.snapshot()
        if state.get("status") != "succeeded":
            code = state.get("errorCode") or "DOWNLOAD_FAILED"
            raise _WindowsCopyFailed(code if re.fullmatch(r"[A-Z0-9_]{1,48}", code) else "DOWNLOAD_FAILED")
        os.replace(state["savedPath"], partial)


def persist_cloud_success_with_optional_download(
    out_dir: pathlib.Path,
    summary: Dict[str, Any],
    *,
    render_id: Any,
    audio_url: Any,
    log_label: str = "最终成品",
    timeout_seconds: float = 180.0,
) -> Dict[str, Any]:
    """先固化云端成功，再尽力保存本地 MP3。

    Suno 已返回 ``complete``、歌曲 ID 与音频地址后，上传事实已经成立。
    本地 CDN 下载只是附加能力；HTTP 403、超时或磁盘写入失败都不能把
    已成立的云端成功改写成失败，更不能诱导客户重复上传。
    """
    result = dict(summary)
    result.setdefault("localAudioPath", None)
    result["localDownloadStatus"] = "pending" if str(audio_url or "").strip() else "not-requested"
    result["localDownloadErrorCode"] = ""
    result["localDownloadWarning"] = ""
    summary_path = out_dir / "SUCCESS_SUMMARY.json"
    # P0 顺序保证：任何网络/磁盘下载动作之前，先把云端成功原子落盘。
    write_json(summary_path, result)

    url = str(audio_url or "").strip()
    rid = str(render_id or "").strip()
    if not url or not rid:
        return result

    started = time.time()
    if compat.IS_WINDOWS and not re.fullmatch(r"[a-zA-Z0-9_-]{6,128}", rid):
        result.update(localAudioPath=None, localDownloadStatus="failed", localDownloadErrorCode="INVALID_RESULT_ID")
        write_json(summary_path, result)
        return result
    local_audio = out_dir / f"final_render_{rid}.mp3"
    partial = local_audio.with_suffix(local_audio.suffix + ".part")
    try:
        partial.unlink(missing_ok=True)
        if compat.IS_WINDOWS:
            _save_windows_render_mp3(result, rid, url, partial, timeout_seconds)
        else:
            with urllib.request.urlopen(url, timeout=max(1.0, float(timeout_seconds))) as resp:
                partial.write_bytes(resp.read())
        os.replace(partial, local_audio)
        result["localAudioPath"] = str(local_audio)
        result["localDownloadStatus"] = "success"
        log(f"[下载] {log_label}已保存：{local_audio}")
    except Exception as exc:
        try:
            partial.unlink(missing_ok=True)
        except Exception:
            pass
        result["localAudioPath"] = None
        result["localDownloadStatus"] = "failed"
        result["localDownloadErrorCode"] = str(exc) if isinstance(exc, _WindowsCopyFailed) else _local_download_error_code(exc)
        result["localDownloadWarning"] = "本地 MP3 下载失败，不影响云端歌曲；请从歌曲页面试听或下载。"
        if compat.IS_WINDOWS and result.get("songUrl"):
            result["localDownloadWarning"] = "本地 MP3 下载失败，不影响云端歌曲。可在上传历史中补下载 MP3，无需重新上传。"
        log("[下载提示] " + result["localDownloadWarning"])
    phases = result.get("phaseSeconds")
    if isinstance(phases, dict):
        phases["download"] = round(time.time() - started, 3)
    write_json(summary_path, result)
    return result


def remember_uploaded_clip(row: Dict[str, Any]) -> None:
    """把已上传素材的最小识别凭据保存到长期目录。

    任务运行目录会被“清理本地临时文件”删除，不能再把线上清理能力依赖在
    临时 manifest 上。这里只保存素材 ID、文件名、时间和用于防串号的账号哈希，
    不保存音频、原始账号、登录凭据或上传算法参数；不因条数超过 5000
    丢弃旧证据，核验清理成功后移除。
    """
    clip_id = str(row.get("clipId") or row.get("clip_id") or "").strip()
    file_name = str(row.get("fileName") or row.get("file_name") or "").strip()
    if not clip_id or not file_name:
        return
    entry = {
        "clipId": clip_id,
        "uploadId": str(row.get("uploadId") or row.get("upload_id") or "").strip(),
        "fileName": file_name,
        "rememberedAt": int(time.time()),
    }
    account = cleanup_protocol.token_account(read_json(TOKEN_FILE, {}))
    if account:
        entry["accountKey"] = account
    evidence_file = APP_ROOT / "evidence/network/uploaded_clip_evidence.json"
    with _CLEANUP_EVIDENCE_LOCK, _cleanup_evidence_file_lock(evidence_file):
        rows = _read_cleanup_evidence_strict(evidence_file)
        rows = [item for item in rows if str(item.get("clipId") or "") != clip_id]
        rows.append(entry)
        _write_cleanup_evidence(evidence_file, rows)


def forget_uploaded_clips(clip_ids: List[str]) -> None:
    wanted = {str(value or "").strip() for value in clip_ids if str(value or "").strip()}
    if not wanted:
        return
    evidence_file = APP_ROOT / "evidence/network/uploaded_clip_evidence.json"
    with _CLEANUP_EVIDENCE_LOCK, _cleanup_evidence_file_lock(evidence_file):
        existing = _read_cleanup_evidence_strict(evidence_file)
        rows = [
            item for item in existing
            if str(item.get("clipId") or "").strip() not in wanted
        ]
        _write_cleanup_evidence(evidence_file, rows)


def find_ffmpeg() -> str:
    # 正式 App 的固定位置是 Resources/bin/ffmpeg。必须先用包内组件，不能让
    # 开发机上 Homebrew 的版本抢在前面，否则同一份安装包会在开发机和客户机
    # 走两套不同的解码/变速实现。
    bundled = pathlib.Path(__file__).resolve().parent.parent / "bin" / compat.exe_name("ffmpeg")
    if bundled.is_file() and os.access(bundled, os.X_OK):
        return str(bundled)
    from_path = shutil_which(compat.exe_name("ffmpeg"))
    if from_path:
        return from_path
    raise RuntimeError("软件安装包缺少音频处理组件 ffmpeg，请重新安装最新版")


def shutil_which(name: str) -> Optional[str]:
    paths = os.environ.get("PATH", "").split(os.pathsep)
    for folder in paths:
        if not folder:
            continue
        candidate = pathlib.Path(folder) / name
        if candidate.exists() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def decode_to_wav(src: pathlib.Path, wav_path: pathlib.Path) -> None:
    wav_path.parent.mkdir(parents=True, exist_ok=True)
    log(f"[解码] 正在读取音频：{src.name}")
    result = subprocess.run(
        [
            find_ffmpeg(),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(src),
            "-ac",
            "2",
            "-ar",
            "44100",
            "-sample_fmt",
            "s16",
            str(wav_path),
        ], **compat.no_window_kwargs(),
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    if result.returncode != 0:
        detail = (result.stdout or "").strip()
        raise RuntimeError(f"音频解码失败，请确认文件可以正常播放。FFmpeg 返回：{detail[:600]}")
    log(f"[解码] 已转成上传格式：{wav_path.name}")


@dataclass
class Segment:
    index: int
    path: pathlib.Path
    fileName: str
    srcStartSec: float
    srcEndSec: float
    timelineStartSec: float
    timelineEndSec: float
    duration: float
    fadeInSec: float = 0.0
    fadeOutSec: float = 0.0
    recoveryDepth: int = 0
    parentFileName: str = ""


# ── [移植自2.3.2] 断点续传：进度按时间线区间落盘 + 覆盖判定 + 重传跳过 ──
# 思路：每个已成功上传的段（含切碎后的子段）把它在成品时间轴上的 [start,end] 区间随 uploaded_rows
# 落盘（emit 时已原子写 progress.json）。重传/重启时读回这些区间，若某个待传段的时间轴区间已被
# 已上传的行【连续覆盖】，就整段跳过、不再重传；只补没覆盖到的段。区间用秒（成品时间轴 timeline），
# 与切碎子段的 timelineStartSec/timelineEndSec 归位口径一致，所以父段被切碎重传后其子段区间拼起来
# 仍能覆盖父段、正确跳过。
def _row_interval(row: Dict[str, Any]) -> tuple[float, float]:
    return (float(row.get("timelineStartSec") or 0.0), float(row.get("timelineEndSec") or 0.0))


def _seg_interval(seg: Segment) -> tuple[float, float]:
    return (float(seg.timelineStartSec), float(seg.timelineEndSec))


def _intervals_overlap(a: tuple[float, float], b: tuple[float, float], eps: float = 0.02) -> bool:
    return a[0] < b[1] - eps and b[0] < a[1] - eps


def rows_cover_segment(rows: List[Dict[str, Any]], seg: Segment, eps: float = 0.24) -> bool:
    """[移植自2.3.2] rows_cover_segment：已上传行的时间线区间是否【连续覆盖】了这个段的区间。
    把与段区间相交的已上传行裁到段内、按起点排序，从段起点起看能否无缝续到段终点（允许 eps 容差）。
    全覆盖=这段之前已经传完（可能是它自己、也可能是它切碎后的子段们）→ 重传时可跳过。"""
    start, end = _seg_interval(seg)
    parts = sorted(
        (max(start, a), min(end, b))
        for a, b in (_row_interval(r) for r in rows)
        if _intervals_overlap((a, b), (start, end), eps=0.02)
    )
    if not parts:
        return False
    cursor = start
    for a, b in parts:
        if a > cursor + eps:
            return False
        cursor = max(cursor, b)
        if cursor >= end - eps:
            return True
    return cursor >= end - eps


def load_progress_rows(progress_path: Optional[pathlib.Path]) -> List[Dict[str, Any]]:
    """[移植自2.3.2] load_progress_rows：读回上次落盘的已上传行（只认真正传成、带 uploadId 的行）。
    读不到/坏文件都当没有进度、从头传，不因残缺进度中断。"""
    if not progress_path or not progress_path.exists():
        return []
    data = read_json(progress_path, None)
    if isinstance(data, list):
        return [r for r in data if isinstance(r, dict) and r.get("uploadId")]
    return []


def sort_rows(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return sorted(rows, key=lambda r: (float(r.get("timelineStartSec") or 0.0), float(r.get("timelineEndSec") or 0.0)))


def dedupe_exact_uploaded_rows(rows: List[Dict[str, Any]]) -> tuple[List[Dict[str, Any]], int]:
    """续传可能把同一个补救子段再次传成；渲染前按文件名+时间线精确去重。

    只去掉完全相同的素材区间，不碰版权补救子段之间刻意保留的 80ms overlap。
    """
    cleaned: List[Dict[str, Any]] = []
    seen = set()
    removed = 0
    for row in sort_rows(rows):
        key = (
            str(row.get("fileName") or ""),
            round(float(row.get("timelineStartSec") or 0.0), 6),
            round(float(row.get("timelineEndSec") or 0.0), 6),
        )
        if key in seen:
            removed += 1
            continue
        seen.add(key)
        cleaned.append(row)
    return cleaned, removed


def find_resume_run(work_base: pathlib.Path, src: pathlib.Path) -> Optional[pathlib.Path]:
    """[移植自2.3.2] find_resume_run：在 work-dir 下找同一源文件、未完成的上一次 run 目录，用于续传。
    命中条件：目录未生成 SUCCESS_SUMMARY.json（=没跑完）、有 split_manifest.json、且 manifest 记录的
    源路径/大小/mtime 与本次源完全一致（防止换了文件还错误续传）、切片 wav 都还在磁盘上。
    命中就复用该目录（进度文件在里面），没有就返回 None 走全新 run。可用 SUNO_RESUME_MAX_AGE_SEC 调时效。"""
    if not work_base.exists():
        return None
    try:
        src_stat = src.stat()
    except Exception:
        return None
    src_resolved = str(src.resolve()).lower()
    try:
        max_age_sec = max(300, int(os.environ.get("SUNO_RESUME_MAX_AGE_SEC", "86400")))
    except Exception:
        max_age_sec = 86400
    cutoff = time.time() - max_age_sec
    try:
        run_dirs = sorted((p for p in work_base.iterdir() if p.is_dir()), key=lambda p: p.stat().st_mtime, reverse=True)
    except Exception:
        return None
    for run_dir in run_dirs:
        try:
            if run_dir.stat().st_mtime < cutoff:
                continue
            if (run_dir / "SUCCESS_SUMMARY.json").exists():
                continue
            manifest_path = run_dir / "split_manifest.json"
            if not manifest_path.exists():
                continue
            manifest = read_json(manifest_path, None)
            if not isinstance(manifest, dict):
                continue
            manifest_source = str(pathlib.Path(str(manifest.get("source") or "")).resolve()).lower()
            if manifest_source != src_resolved:
                continue
            if int(manifest.get("sourceSize") or -1) != int(src_stat.st_size):
                continue
            if int(manifest.get("sourceMtimeNs") or -1) != int(src_stat.st_mtime_ns):
                continue
            segment_items = manifest.get("segments") or []
            if not segment_items:
                continue
            if any(
                not pathlib.Path(str(item.get("path") or "")).exists()
                for item in segment_items
                if isinstance(item, dict)
            ):
                continue
        except Exception:
            continue
        return run_dir
    return None


class UploadRejectedError(RuntimeError):
    def __init__(self, message: str, payload: Optional[Dict[str, Any]] = None, policy_block: bool = False):
        super().__init__(message)
        self.payload = payload or {}
        self.policy_block = policy_block


class UploadAuthError(RuntimeError):
    pass


def is_policy_block_payload(payload: Dict[str, Any]) -> bool:
    joined = " ".join(str(payload.get(k) or "") for k in ["status", "error_type", "error_message", "message"]).lower()
    return any(
        marker in joined
        for marker in [
            "audible_magic",
            "matches an existing recording",
            "copyright",
            "content policy",
            "rights",
            "dmca",
        ]
    )


def is_policy_block_error(exc: Exception) -> bool:
    if isinstance(exc, UploadRejectedError):
        return exc.policy_block
    msg = str(exc).lower()
    return any(
        marker in msg
        for marker in [
            "audible_magic",
            "matches an existing recording",
            "版权/已有录音库",
            "copyright",
            "content policy",
            "dmca",
        ]
    )


def is_auth_error(exc: Exception) -> bool:
    if isinstance(exc, UploadAuthError):
        return True
    msg = str(exc).lower()
    return any(marker in msg for marker in ["-> 401", "401:", "unauthorized", "unauthenticated"])


_ARRAY_TYPECODE = {1: "b", 2: "h", 4: "i"}


def _pcm_samples(raw: bytes, sample_width: int):
    import array
    code = _ARRAY_TYPECODE.get(sample_width)
    if not code:
        raise ValueError(f"unsupported sample width: {sample_width}")
    a = array.array(code)
    usable = len(raw) - (len(raw) % sample_width)
    a.frombytes(raw[:usable])
    return a


def _pcm_rms(raw: bytes, sample_width: int) -> float:
    """audioop.rms 的替代（3.13 移除 audioop 后用纯 Python）。"""
    if audioop is not None:
        return float(audioop.rms(raw, sample_width))
    samples = _pcm_samples(raw, sample_width)
    if not samples:
        return 0.0
    return (sum(s * s for s in samples) / len(samples)) ** 0.5


def _pcm_peak(raw: bytes, sample_width: int) -> float:
    """audioop.max 的替代。"""
    if audioop is not None:
        return float(audioop.max(raw, sample_width))
    samples = _pcm_samples(raw, sample_width)
    if not samples:
        return 0.0
    return float(max(abs(s) for s in samples))


def low_energy_score(
    pcm: bytes,
    center_sec: float,
    rate: int,
    bytes_per_frame: int,
    sample_width: int,
    total_frames: int,
    window_sec: float = 0.12,
) -> float:
    half_frames = max(1, int(round(window_sec * rate / 2)))
    center_frame = int(round(center_sec * rate))
    start_frame = max(0, center_frame - half_frames)
    end_frame = min(total_frames, center_frame + half_frames)
    raw = pcm[start_frame * bytes_per_frame : end_frame * bytes_per_frame]
    if not raw:
        return float("inf")
    try:
        return float(_pcm_rms(raw, sample_width)) + float(_pcm_peak(raw, sample_width)) * 0.12
    except Exception:
        return float("inf")


def find_low_energy_cut(
    pcm: bytes,
    target_sec: float,
    lower_sec: float,
    upper_sec: float,
    total_sec: float,
    rate: int,
    bytes_per_frame: int,
    sample_width: int,
    total_frames: int,
) -> float:
    lower_sec = max(0.0, min(total_sec, lower_sec))
    upper_sec = max(lower_sec, min(total_sec, upper_sec))
    if upper_sec - lower_sec < 0.04:
        return max(0.0, min(total_sec, target_sec))
    step_sec = 0.02
    best_sec = target_sec
    best_score = float("inf")
    steps = int(round((upper_sec - lower_sec) / step_sec))
    for i in range(steps + 1):
        sec = lower_sec + i * step_sec
        distance_penalty = abs(sec - target_sec) * 75.0
        score = low_energy_score(pcm, sec, rate, bytes_per_frame, sample_width, total_frames) + distance_penalty
        if score < best_score:
            best_score = score
            best_sec = sec
    return max(0.0, min(total_sec, best_sec))


# ── [移植自2.3.2] numpy RMS 包络：percentile-80 偏晚静点切片 + 切碎重切找静点的公共底座 ──
def _read_wav_np(path: pathlib.Path):
    """[移植自2.3.2] read_wav_np：读 16-bit PCM WAV -> (int16 ndarray[n,ch], rate, ch)。"""
    with wave.open(str(path), "rb") as w:
        ch = w.getnchannels()
        rate = w.getframerate()
        sw = w.getsampwidth()
        n = w.getnframes()
        if sw != 2:
            raise RuntimeError(f"只支持 16-bit PCM WAV, got sampwidth={sw}")
        raw = w.readframes(n)
    arr = np.frombuffer(raw, dtype="<i2").reshape(-1, ch)
    return arr, rate, ch


def _write_wav_np(path: pathlib.Path, arr, rate: int, ch: int) -> None:
    """[移植自2.3.2] write_wav_np。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    arr = np.ascontiguousarray(np.clip(arr, -32768, 32767).astype("<i2"))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(ch)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(arr.tobytes())


def _local_rms_envelope(arr, rate: int, step_ms: int = 10, rms_ms: int = 50):
    """[移植自2.3.2] local_rms_envelope：滑窗 RMS 能量包络，返回 (rms 数组, step_sec)。
    用累积平方和 O(n) 算，供 percentile 静点选择使用。"""
    if arr.ndim == 2:
        mono = arr.astype(np.float32).mean(axis=1)
    else:
        mono = arr.astype(np.float32)
    if len(mono) == 0:
        raise ValueError("empty audio array")
    step = max(1, int(step_ms / 1000.0 * rate))
    win = max(1, int(rms_ms / 1000.0 * rate))
    half = win // 2
    sq = mono.astype(np.float64) ** 2
    cumsq = np.concatenate(([0.0], np.cumsum(sq)))
    centers = np.arange(0, len(mono), step, dtype=np.int64)
    a = np.clip(centers - half, 0, len(mono))
    b = np.clip(centers + half, 0, len(mono))
    lengths = np.maximum(1, b - a).astype(np.float64)
    rms = np.sqrt((cumsq[b] - cumsq[a]) / lengths).astype(np.float32)
    return rms, step / float(rate)


def local_split_plan_np(
    pcm: bytes,
    channels: int,
    sample_width: int,
    rate: int,
    total_sec: float,
    target_sec: float,
    max_sec: float,
    search_sec: float,
) -> List[float]:
    """对齐 Win 3.1 `algo_client._pick_low_energy_cut/_build_cut_plan`。

    在 `target-search` 到 `max` 窗口内，按 `RMS归一化 + 0.35*瞬时绝对值归一化`
    取最低分点；不再使用 Mac 旧的 percentile-80 “尽量靠后”算法。
    """
    if sample_width != 2:
        raise RuntimeError("percentile 静点切片仅支持 16-bit PCM")
    arr = np.frombuffer(pcm, dtype="<i2")
    usable = len(arr) - (len(arr) % max(1, channels))
    arr = arr[:usable].reshape(-1, channels)
    mono = arr.astype(np.float32).mean(axis=1) if channels > 1 else arr[:, 0].astype(np.float32)
    rms, step_sec = _local_rms_envelope(arr, rate)
    step_frames = max(1, int(round(step_sec * rate)))
    centers = np.arange(0, len(mono), step_frames, dtype=np.int64)
    abs_env = np.abs(mono[centers]).astype(np.float32)
    env_len = min(len(rms), len(abs_env))
    rms = rms[:env_len]
    abs_env = abs_env[:env_len]
    duration = total_sec
    nominal_max = max(0.5, float(max_sec))
    target = min(float(target_sec), nominal_max)
    search = max(0.0, float(search_sec))
    cuts = [0.0]
    cur = 0.0
    while cur < duration - 0.02:
        remaining = duration - cur
        if remaining <= nominal_max:
            cuts.append(round(duration, 3))
            break
        lo = cur + max(0.0, target - search)
        hi = min(cur + nominal_max, duration)
        a = max(0, int(lo / step_sec))
        b = min(len(rms) - 1, int(hi / step_sec))
        if b <= a:
            cut = min(duration, cur + target)
        else:
            window_rms = rms[a:b + 1]
            window_abs = abs_env[a:b + 1]
            rms_norm = window_rms / (float(np.max(window_rms)) + 1e-9)
            abs_norm = window_abs / (float(np.max(window_abs)) + 1e-9)
            best = int(np.argmin(rms_norm + 0.35 * abs_norm))
            cut = int(a + best) * step_sec
        if cut <= cur + 0.05:
            cut = min(duration, cur + target)
        cuts.append(round(cut, 3))
        cur = cut
    if cuts[-1] < duration - 0.001:
        cuts.append(round(duration, 3))
    return cuts


def local_smart_cuts(
    pcm: bytes,
    rate: int,
    bytes_per_frame: int,
    sample_width: int,
    total_frames: int,
    total_sec: float,
    target_sec: float,
    max_sec: float,
    search_sec: float,
) -> List[float]:
    cuts = [0.0]
    cursor = 0.0
    min_seg_sec = max(0.8, target_sec * 0.55)
    while cursor < total_sec - 0.05:
        nominal_end = min(total_sec, cursor + target_sec)
        if nominal_end >= total_sec:
            break
        lower = max(cursor + min_seg_sec, nominal_end - search_sec)
        upper = min(total_sec, cursor + max_sec, nominal_end + search_sec)
        end = find_low_energy_cut(pcm, nominal_end, lower, upper, total_sec, rate, bytes_per_frame, sample_width, total_frames)
        if end <= cursor + 0.2:
            end = nominal_end
        if end - cursor > max_sec:
            end = cursor + max_sec
        if total_sec - end < min_seg_sec:
            break
        cuts.append(round(end, 3))
        cursor = end
    cuts.append(round(total_sec, 3))
    return cuts


def random_even_cuts(total_sec: float, min_sec: float = 5.0, max_sec: float = 5.6) -> List[float]:
    """把整段按随机 [min_sec, max_sec] 秒切开，每段长度各不相同。返回切点列表（含 0 和总时长）。"""
    lo = max(0.2, float(min_sec))
    hi = max(lo, float(max_sec))
    total = max(0.0, float(total_sec))
    if total <= hi:
        return [0.0, round(total, 3)]

    # 旧实现会把不足 lo 的尾巴直接并入上一段，最后一段可能因此超过 hi。
    # 先选一个总长度可行的段数，再逐段随机分配，同时为剩余段保留
    # [lo, hi] 空间；这样既有随机性，又严格不产生超长尾段。
    min_count = max(1, int(math.ceil(total / hi)))
    max_count = max(1, int(math.floor(total / lo)))
    if min_count > max_count:
        # 只会出现在很短或极窄的边界输入；均匀切开仍保证不超 hi。
        count = min_count
        return [round(total * i / count, 3) for i in range(count)] + [round(total, 3)]
    preferred = int(round(total / ((lo + hi) / 2.0)))
    count = min(max(preferred, min_count), max_count)
    durations: List[float] = []
    remaining = total
    for index in range(count - 1):
        after = count - index - 1
        lower = max(lo, remaining - hi * after)
        upper = min(hi, remaining - lo * after)
        duration = random.uniform(lower, upper) if upper > lower else lower
        durations.append(duration)
        remaining -= duration
    durations.append(remaining)

    cuts = [0.0]
    cursor = 0.0
    for duration in durations[:-1]:
        cursor += duration
        cuts.append(round(cursor, 3))
    cuts.append(round(total, 3))
    return cuts


def lyric_aware_cuts(
    audio_path: pathlib.Path,
    total_sec: float,
    max_len: float = 6.0,
    min_len: float = 0.5,
    model_name: str = "small",
) -> List[float]:
    """
    用 Whisper 识别歌词的词级时间戳，让切点落在句子内部：
      - 保证没有任何一段包含一句完整歌词（每句强制从内部切开）；
      - 每段时长 <= max_len 秒。
    依赖 faster_whisper（惰性导入，缺库时由调用方回退到随机切片）。
    """
    from faster_whisper import WhisperModel  # noqa: 惰性导入

    model = WhisperModel(model_name, device="cpu", compute_type="int8")
    segs_gen, info = model.transcribe(str(audio_path), language="zh", word_timestamps=True)
    sentences = []
    for s in segs_gen:
        words = [(w.start, w.end) for w in (s.words or []) if w.end and w.start is not None and w.end > w.start]
        if words:
            sentences.append((words[0][0], words[-1][1], words))
    if not sentences:
        raise RuntimeError("Whisper 未识别到歌词词时间戳")

    word_bounds = sorted(
        (w[i][1] + w[i + 1][0]) / 2.0
        for (_s, _e, w) in sentences
        for i in range(len(w) - 1)
    )
    cuts = {0.0, round(total_sec, 3)}
    # 每句强制内部断一刀（多词句取最接近句中点的词边界；单词句从词中间切）
    for (st, en, w) in sentences:
        mid = (st + en) / 2.0
        if len(w) >= 2:
            bs = [(w[i][1] + w[i + 1][0]) / 2.0 for i in range(len(w) - 1)]
            cuts.add(round(min(bs, key=lambda b: abs(b - mid)), 3))
        else:
            cuts.add(round((w[0][0] + w[0][1]) / 2.0, 3))
    # 强制相邻切点 <= max_len（优先落在词边界，否则硬切）
    cs = sorted(c for c in cuts if 0.0 <= c <= total_sec)
    final = [cs[0]]
    for nxt in cs[1:]:
        while nxt - final[-1] > max_len:
            target = final[-1] + max_len
            cand = [b for b in word_bounds if final[-1] + 0.3 < b <= target]
            final.append(round(max(cand) if cand else target, 3))
        final.append(round(nxt, 3))
    # 合并过短段
    merged = [final[0]]
    for c in final[1:]:
        if c != final[-1] and c - merged[-1] < min_len:
            continue
        merged.append(c)
    out = sorted(set(merged))
    log(
        f"[切片] 歌词识别完成：{len(sentences)} 句 -> {len(out) - 1} 段"
        f"（每段≤{max_len:.0f}s、不含完整整句；模型 {model_name}，音频 {info.duration:.0f}s）"
    )
    return out


def split_wav(
    src: pathlib.Path,
    out_dir: pathlib.Path,
    target_sec: float = 4.0,
    max_sec: float = 4.0,
    split_mode: str = "even",
    search_sec: float = 1.0,
    overlap_sec: float = 0.0,
    remote_cut_url: str = "",
    remote_cut_api_key: str = "",
    remote_fallback: bool = True,
    rand_min_sec: float = 5.0,
    rand_max_sec: float = 5.6,
    lyric_max_sec: float = 6.0,
) -> tuple[List[Segment], Dict[str, Any]]:
    _guard("check_split")  # 切片入口多点校验（软模式失败不拦）
    wav_path = out_dir / "decoded_original.wav"
    decode_to_wav(src, wav_path)
    seg_dir = out_dir / "segments"
    seg_dir.mkdir(parents=True, exist_ok=True)
    with wave.open(str(wav_path), "rb") as wf:
        channels = wf.getnchannels()
        sample_width = wf.getsampwidth()
        rate = wf.getframerate()
        total_frames = wf.getnframes()
        pcm = wf.readframes(total_frames)
    bytes_per_frame = channels * sample_width
    total_sec = total_frames / float(rate)
    segments: List[Segment] = []
    stem = src.stem.replace(" ", "_")
    target_sec = max(1.0, float(target_sec))
    max_sec = max(target_sec, float(max_sec))
    search_sec = max(0.0, float(search_sec))
    overlap_sec = max(0.0, float(overlap_sec))
    split_mode = split_mode if split_mode in ("remote", "smart", "even", "random", "lyric") else "lyric"

    algo_version = ""
    algo_response: Dict[str, Any] = {}
    if split_mode == "remote":
        if remote_cut_client is None:
            if not remote_fallback:
                raise RuntimeError("远端智能切点组件不可用")
            cuts = local_smart_cuts(
                pcm, rate, bytes_per_frame, sample_width, total_frames,
                total_sec, target_sec, max_sec, search_sec,
            )
            algo_version = "local-smart-fallback"
            algo_response = {"fallbackReason": "remote cut component unavailable"}
        else:
            try:
                log(f"[切片] 请求远端智能切点：目标 {target_sec} 秒，最长 {max_sec} 秒，搜索窗口 {search_sec} 秒")
                cuts, algo_response = remote_cut_client.remote_split_plan(
                    pcm,
                    channels,
                    sample_width,
                    rate,
                    target_sec=target_sec,
                    max_sec=max_sec,
                    search_sec=search_sec,
                    overlap_sec=overlap_sec,
                    remote_url=remote_cut_url,
                    api_key=remote_cut_api_key,
                )
                algo_version = str(algo_response.get("algo_version") or algo_response.get("algoVersion") or "remote-cut-v1")
            except Exception as exc:
                if not remote_fallback:
                    raise
                log(f"[切片] 远端智能切点不可用，改用本地智能切点：{exc}")
                cuts = local_smart_cuts(pcm, rate, bytes_per_frame, sample_width, total_frames, total_sec, target_sec, max_sec, search_sec)
                algo_version = "local-smart-fallback"
                algo_response = {"fallbackReason": str(exc)}
    elif split_mode == "smart":
        # [移植自2.3.2] 偏晚静点切片：优先用 percentile-80 取搜索窗内最靠后的静点（切唱句间隙、少碎片）；
        # 缺 numpy 时回退到我们原来的 min-energy 智能切点。
        if np is not None:
            try:
                log(f"[切片] 使用 Win 3.1 低能量切点：目标 {target_sec} 秒，最长 {max_sec} 秒")
                cuts = local_split_plan_np(pcm, channels, sample_width, rate, total_sec, target_sec, max_sec, search_sec)
                algo_version = "win31-low-energy"
            except Exception as exc:
                log(f"[切片] 偏晚静点切片不可用，回退 min-energy 智能切点：{exc}")
                cuts = local_smart_cuts(pcm, rate, bytes_per_frame, sample_width, total_frames, total_sec, target_sec, max_sec, search_sec)
                algo_version = "local-smart"
        else:
            log(f"[切片] 使用本地智能切点：目标 {target_sec} 秒，最长 {max_sec} 秒")
            cuts = local_smart_cuts(pcm, rate, bytes_per_frame, sample_width, total_frames, total_sec, target_sec, max_sec, search_sec)
            algo_version = "local-smart"
    elif split_mode == "lyric":
        # 产品端的“最长 5.5 秒”必须是真的硬上限；旧代码会被
        # lyric_max_sec=6.0 偷偷抬到 6 秒，与 UI 和 Win 3.1 都不一致。
        lyric_limit = max_sec
        log(f"[切片] 使用歌词感知切片：识别歌词后从句内下刀，每段≤{lyric_limit:.1f} 秒、不含完整整句")
        try:
            cuts = lyric_aware_cuts(wav_path, total_sec, max_len=lyric_limit)
            algo_version = "lyric-whisper"
        except Exception as exc:
            # 旧逻辑无论 UI 传入什么目标，都固定回退到 5.0~5.6s，
            # 导致界面段长与实际切片不一致。回退必须跟随当前目标。
            fallback_min = max(1.0, min(target_sec, max_sec) - 0.4)
            fallback_max = max(fallback_min, max_sec)
            log(
                f"[切片] 歌词识别不可用，回退随机长段 "
                f"{fallback_min:.1f}-{fallback_max:.1f}s：{exc}"
            )
            cuts = random_even_cuts(total_sec, fallback_min, fallback_max)
            algo_version = "lyric-fallback-random"
    elif split_mode == "random":
        log(f"[切片] 使用随机均匀切片：每段 {rand_min_sec:.1f}-{rand_max_sec:.1f} 秒（长度各不相同）")
        cuts = random_even_cuts(total_sec, rand_min_sec, rand_max_sec)
        algo_version = "local-random-5s"
    else:
        log(f"[切片] 使用固定均匀切片：每段约 {min(target_sec, max_sec)} 秒")
        if remote_cut_client is not None:
            cuts = remote_cut_client.local_even_cuts(total_sec, min(target_sec, max_sec))
        else:
            step = max(0.1, min(target_sec, max_sec))
            cuts = [0.0]
            cursor = step
            while cursor < total_sec:
                cuts.append(cursor)
                cursor += step
            cuts.append(total_sec)
        algo_version = "local-even"

    for i in range(len(cuts) - 1):
        cursor = float(cuts[i])
        end = float(cuts[i + 1])
        start_frame = int(round(cursor * rate))
        end_frame = int(round(end * rate))
        raw = pcm[start_frame * bytes_per_frame : end_frame * bytes_per_frame]
        name = f"{stem}_part{i + 1:02d}_{cursor:.2f}s-{end:.2f}s.wav"
        path = seg_dir / name
        with wave.open(str(path), "wb") as out:
            out.setnchannels(channels)
            out.setsampwidth(sample_width)
            out.setframerate(rate)
            out.writeframes(raw)
        duration = max(0.01, end - cursor)
        segments.append(
            Segment(
                index=i + 1,
                path=path,
                fileName=name,
                srcStartSec=cursor,
                srcEndSec=end,
                timelineStartSec=cursor,
                timelineEndSec=end,
                duration=duration,
                fadeInSec=0.0,
                fadeOutSec=0.0,
            )
        )
        log(f"[切片] 第 {i + 1} 段：{cursor:.2f}-{end:.2f} 秒")
    manifest = {
        "source": str(src),
        "sourceSize": src.stat().st_size,
        "sourceMtimeNs": src.stat().st_mtime_ns,
        "decodedWav": str(wav_path),
        "duration": total_sec,
        "cuts": cuts,
        "segments": [seg.__dict__ | {"path": str(seg.path)} for seg in segments],
        "algoVersion": algo_version,
        "algoResponse": algo_response,
        "targetSec": target_sec,
        "maxSec": max_sec,
        "searchSec": search_sec,
        "overlapSec": overlap_sec,
        "remoteCutUrl": remote_cut_url,
    }
    write_json(out_dir / "split_manifest.json", manifest)
    return segments, manifest


def safe_audio_stem(name: str) -> str:
    stem = pathlib.Path(name or "audio").stem.strip().replace(" ", "_")
    cleaned = "".join(ch if ch.isalnum() or ch in "._-\u4e00-\u9fff" else "_" for ch in stem)
    return cleaned.strip("._-") or "audio"


def wav_duration(path: pathlib.Path) -> float:
    with wave.open(str(path), "rb") as wf:
        frames = wf.getnframes()
        rate = wf.getframerate()
    if rate <= 0:
        raise RuntimeError(f"无法读取片段时长: {path}")
    return frames / float(rate)


def load_source_list(path: pathlib.Path) -> List[Dict[str, Any]]:
    data = read_json(path, None)
    if isinstance(data, dict):
        files = data.get("files") or data.get("sources") or []
    else:
        files = data or []
    if not isinstance(files, list) or not files:
        raise RuntimeError(f"片段清单为空: {path}")

    rows: List[Dict[str, Any]] = []
    for item in files:
        if isinstance(item, str):
            rows.append({"path": item, "name": pathlib.Path(item).name})
        elif isinstance(item, dict):
            src = str(item.get("path") or "")
            if src:
                rows.append({"path": src, "name": str(item.get("name") or pathlib.Path(src).name)})
    if not rows:
        raise RuntimeError(f"片段清单没有有效文件: {path}")
    return rows


def prepare_presplit_segments(source_items: List[Dict[str, Any]], out_dir: pathlib.Path) -> tuple[List[Segment], Dict[str, Any]]:
    seg_dir = out_dir / "segments"
    seg_dir.mkdir(parents=True, exist_ok=True)
    segments: List[Segment] = []
    manifest_sources: List[Dict[str, Any]] = []
    timeline = 0.0

    for i, item in enumerate(source_items, start=1):
        src = pathlib.Path(str(item.get("path") or "")).expanduser().resolve()
        if not src.exists():
            raise RuntimeError(f"片段文件不存在: {src}")
        original_name = str(item.get("name") or src.name)
        wav_name = f"uploaded_part{i:02d}_{safe_audio_stem(original_name)}.wav"
        wav_path = seg_dir / wav_name
        decode_to_wav(src, wav_path)
        duration = wav_duration(wav_path)
        if duration <= 0:
            raise RuntimeError(f"片段时长异常: {src}")
        seg = Segment(
            index=i,
            path=wav_path,
            fileName=wav_name,
            srcStartSec=0.0,
            srcEndSec=duration,
            timelineStartSec=timeline,
            timelineEndSec=timeline + duration,
            duration=duration,
            fadeInSec=0.0,
            fadeOutSec=0.0,
        )
        segments.append(seg)
        manifest_sources.append(
            {
                "index": i,
                "source": str(src),
                "sourceName": original_name,
                "sourceSize": src.stat().st_size,
                "sourceMtimeNs": src.stat().st_mtime_ns,
                "preparedWav": str(wav_path),
                "duration": duration,
                "timelineStartSec": seg.timelineStartSec,
                "timelineEndSec": seg.timelineEndSec,
            }
        )
        log(f"[预切片] 第 {i} 段：{original_name} -> {wav_name}，时长 {duration:.2f} 秒")
        timeline += duration

    manifest = {
        "mode": "pre-split-upload",
        "sources": manifest_sources,
        "duration": timeline,
        "segments": [seg.__dict__ | {"path": str(seg.path)} for seg in segments],
        "algoVersion": "external-pre-split",
        "processing": "none",
    }
    write_json(out_dir / "split_manifest.json", manifest)
    return segments, manifest


def load_segments_from_manifest(manifest_path: pathlib.Path) -> List[Segment]:
    """[移植自2.3.2] 断点续传：从上次落盘的 split_manifest.json 重建 Segment 列表（切片 wav 已在磁盘上）。
    manifest 里的每段是 Segment.__dict__ | {"path": str}，这里按字段回填成 Segment，缺字段给安全默认，
    保证时间轴口径（timelineStartSec/EndSec）与上次一致，续传的覆盖判定才准。"""
    data = read_json(manifest_path, None)
    if not isinstance(data, dict):
        raise RuntimeError(f"续传切片清单无法读取: {manifest_path}")
    items = data.get("segments") or []
    segments: List[Segment] = []
    for i, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            continue
        path = pathlib.Path(str(item.get("path") or ""))
        if not path.exists():
            raise RuntimeError(f"续传切片文件缺失，无法续传: {path}")
        segments.append(
            Segment(
                index=int(item.get("index") or i),
                path=path,
                fileName=str(item.get("fileName") or path.name),
                srcStartSec=float(item.get("srcStartSec") or 0.0),
                srcEndSec=float(item.get("srcEndSec") or 0.0),
                timelineStartSec=float(item.get("timelineStartSec") or 0.0),
                timelineEndSec=float(item.get("timelineEndSec") or 0.0),
                duration=float(item.get("duration") or 0.0),
                fadeInSec=float(item.get("fadeInSec") or 0.0),
                fadeOutSec=float(item.get("fadeOutSec") or 0.0),
                recoveryDepth=int(item.get("recoveryDepth") or 0),
                parentFileName=str(item.get("parentFileName") or ""),
            )
        )
    if not segments:
        raise RuntimeError(f"续传切片清单为空: {manifest_path}")
    return segments


class AdaptiveRateLimiter:
    """全局自适应限速器（AIMD）：所有 Suno API 调用共享一个它。
    瓶颈是 Suno 的【请求频率上限】（撞了返回 429），不是并发本身。
    思路：成功就一点点提速（间隔 -additive），撞 429 就立刻大幅降速（间隔 ×factor），
    自动逼近 Suno 的真实频率上限——不用人工猜数。这样上传并发可以大胆拉高，
    总请求速率被这里压在阈值下、几乎不再触发 429，整体反而更快。"""

    def __init__(self, min_interval: float = 0.3, max_interval: float = 15.0, start_interval: float = 0.5):
        # [2026-07-14 实测重设] 打 Suno 真实接口验证：它限的是【一段时间的总请求配额】(令牌桶)，
        # 不是瞬时速率——连发 12 个能过、之后慢发反而 429。所以主动自适应控速、逼近配额补充速率：
        #   撞 429 → interval ×2 大幅降速（0.5→1→2→4→8→15s）；顺了 → ×0.9 缓慢提速。
        # max 拉到 15s（能真降到很慢、应对配额撞穿），不再是之前 1.2s 封顶那种压不住配额的假限速。
        # 想临时关掉做 A/B：设环境变量 SUNO_NO_RATE=1（见 acquire）。
        self.min = min_interval
        self.max = max_interval
        self.interval = start_interval
        self.next_at = 0.0
        self.lock = threading.Lock()

    def acquire(self) -> None:
        if os.environ.get("SUNO_NO_RATE") == "1":
            return   # A/B 测速：完全关掉全局限速，纯靠并发爬坡（撞 429 风险自负）
        with self.lock:
            now = time.monotonic()
            wait = max(0.0, self.next_at - now)
            self.next_at = max(now, self.next_at) + self.interval
        if wait > 0:
            time.sleep(wait)

    def on_success(self) -> None:
        with self.lock:
            # 顺一个 → 缓慢提速（×0.9），慢慢逼近 Suno 当前允许的配额速率
            self.interval = max(self.min, self.interval * 0.90)

    def on_rate_limited(self) -> None:
        with self.lock:
            # 撞配额 → 大幅降速（×2），快速退到 Suno 能接受的速率，别继续猛灌把配额撞穿
            self.interval = min(self.max, self.interval * 2.0)
            self.next_at = time.monotonic() + self.interval      # 立即冷却一拍


# 模块级单例（旧的单一 AIMD 限速器，保留兼容；新版改用下面的分桶冷却，api() 不再调用它）
SUNO_RATE = AdaptiveRateLimiter()


# ── [对齐 Win 3.1] 分桶限流：submit/process/global 三桶各自冷却 ──────────────
# 撞 429 只冷却对应桶（多数是 submit=创建上传/finish），不拖累轮询和其它请求；
# 请求前按桶等到冷却结束再发，避免一撞再撞。Mac 旧的单一 AIMD 限速器缺这个，
# 是这次「撞 429 暴增、越用越慢」的根因——现整套对齐 3.1。
_RATE_LIMIT_LOCK = threading.Lock()
# 墙钟只用于客户可读的截止时间；实际放行必须使用单调时钟，不能靠调系统时间跳过。
_RATE_LIMIT_UNTIL: Dict[str, float] = {}
_RATE_LIMIT_MONOTONIC_UNTIL: Dict[str, float] = {}
_RATE_LIMIT_RECOVERING: set = set()
_RATE_LIMIT_NEXT_PROBE_AT: Dict[str, float] = {}
_RATE_LIMIT_RECOVERY_SUCCESSES: Dict[str, int] = {}
_RATE_LIMIT_EPOCH: Dict[str, int] = {}
_RATE_LIMIT_INFLIGHT: Dict[str, Any] = {}
# [2026-07-19 窗口标定] init 429 阶梯等待的档位状态与恢复判定探针数。
# 实测分布：自然恢复 90~254.4s（典型约 194s），偶发 >260s；30s 密集探测会续窗。
_RATE_INIT_TIER: Dict[str, int] = {}
_RATE_INIT_TIER_LAST_AT: Dict[str, float] = {}
_RATE_RECOVERY_PROBES = int(os.environ.get("SUNO_429_RECOVERY_PROBES", "2"))
_RATE_EPISODE_LOG = APP_ROOT / "derived" / "ratelimit_episodes.jsonl"
_RATE_EPISODE_LOG_LOCK = threading.Lock()


def _rate_init_tier(bucket: str) -> int:
    """同一限流 episode 内 init 429 的档位（0=首档）。
    同一批并发 429（5 秒内）共享同一档，只升档一次；episode 边界由
    metric_start_rate_episode 判定（新 episode 时清零）。"""
    now = time.monotonic()
    with _RATE_LIMIT_LOCK:
        last = float(_RATE_INIT_TIER_LAST_AT.get(bucket, 0.0))
        if last <= 0.0 or now - last > 5.0:
            _RATE_INIT_TIER[bucket] = int(_RATE_INIT_TIER.get(bucket, 0)) + 1
        _RATE_INIT_TIER_LAST_AT[bucket] = now
        return max(0, int(_RATE_INIT_TIER.get(bucket, 1)) - 1)


def _rate_init_tier_reset(bucket: str) -> None:
    with _RATE_LIMIT_LOCK:
        _RATE_INIT_TIER.pop(bucket, None)
        _RATE_INIT_TIER_LAST_AT.pop(bucket, None)


def _append_rate_episode_log(event: Dict[str, Any]) -> None:
    """限流 episode 持续标定日志：每次 init 429 与恢复各追加一行 JSON，
    落盘 APP_ROOT/derived/ratelimit_episodes.jsonl，绝不影响主流程。"""
    try:
        _RATE_EPISODE_LOG.parent.mkdir(parents=True, exist_ok=True)
        row = {"ts": round(time.time(), 3), **event}
        line = json.dumps(row, ensure_ascii=False, sort_keys=True)
        with _RATE_EPISODE_LOG_LOCK:
            with open(_RATE_EPISODE_LOG, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
    except Exception:
        pass


class SubmitRequestPacer:
    """只给创建上传 init 使用的轻量匀速器。

    当前账号真机证据：29 段中 init 撞 23 次 429，而 upload-finish 为 0 次。
    旧实现把两类请求共用 6 秒节拍与同一冷却桶，白白占掉一半吞吐。现在 init
    固定约 12.5 秒一次（约 4.8 段/分钟），finish 独立立即完成；53 段理论约
    10 分 50 秒，优先避免 235/268 秒的关窗，整单反而更快。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._base_interval = max(
            0.0,
            float(os.environ.get("SUNO_SUBMIT_REQUEST_SPACING_SEC", "12.5")),
        )
        self._interval = self._base_interval
        self._next_at = 0.0
        self._successes = 0

    @property
    def interval(self) -> float:
        with self._lock:
            return self._interval

    def configure(self, interval: float) -> None:
        """为独立工作流切换节奏；每次 CLI 都是独立进程，不影响其它任务。"""
        with self._lock:
            self._base_interval = max(0.0, float(interval))
            self._interval = self._base_interval
            self._next_at = 0.0
            self._successes = 0

    def acquire(self) -> None:
        if os.environ.get("SUNO_NO_RATE") == "1" or self._base_interval <= 0:
            return
        with self._lock:
            now = time.monotonic()
            target = max(now, self._next_at)
            self._next_at = target + self._interval
        wait = target - time.monotonic()
        if wait > 0.01:
            time.sleep(wait)

    def on_rate_limit(self) -> None:
        if self._base_interval <= 0:
            return
        with self._lock:
            self._successes = 0
            self._interval = min(30.0, max(self._base_interval, self._interval * 1.25))
            self._next_at = max(
                self._next_at,
                time.monotonic() + self._interval,
            )

    def on_success(self) -> None:
        if self._base_interval <= 0:
            return
        with self._lock:
            self._successes += 1
            if self._successes >= 3 and self._interval > self._base_interval:
                self._interval = self._base_interval
                self._successes = 0


_SUBMIT_REQUEST_PACER = SubmitRequestPacer()


class SubmitQuotaGate:
    """创建上传（init）配额的主动闸门与限流后恢复错峰器。

    真机证据显示 429 都发生在 POST /api/uploads/audio/，
    upload-finish 与处理查询没有撞到同一限额。因此只给 init 错峰和判定恢复，
    不再让已成功创建的上传收尾请求陪等，也不再把 finish 成功误判为配额恢复。
    """

    def __init__(
        self,
        max_requests: int = 9,
        window_sec: float = 65.0,
        proactive: bool = True,
        fast_spacing_sec: float = 0.0,
    ) -> None:
        self.max_requests = max(1, int(max_requests))
        self.window_sec = max(1.0, float(window_sec))
        self.proactive = bool(proactive)
        self.fast_spacing_sec = max(0.0, float(fast_spacing_sec))
        self._fast_paced = bool(not self.proactive and self.fast_spacing_sec > 0)
        self._lock = threading.Lock()
        self._tokens = float(self.max_requests)
        self._refill_per_sec = float(self.max_requests) / self.window_sec
        self._updated_at = time.monotonic()
        self._blocked_until = 0.0
        self._last_rate_event = 0.0
        self._rate_event_count = 0
        self._success_after_rate = 0
        self._recovery_spacing_sec = self.fast_spacing_sec if self._fast_paced else 0.0
        self._next_at = 0.0
        self._episode_started_at = 0.0
        self._first_success_after_rate_sec: Optional[float] = None

    def acquire(self) -> None:
        if os.environ.get("SUNO_NO_RATE") == "1":
            return
        while True:
            wait = 0.0
            with self._lock:
                now = time.monotonic()
                # fast_spacing_sec > 0 时全程匀速；一旦撞限流，
                # 在原有匀速之上再叠加共享冷却，防止双 lane 在边界连撞。
                if (
                    not self.proactive
                    and not self._fast_paced
                    and self._rate_event_count <= 0
                ):
                    return
                if not self.proactive:
                    if now >= self._blocked_until and now >= self._next_at:
                        if self._recovery_spacing_sec > 0:
                            self._next_at = now + self._recovery_spacing_sec
                        return
                    target = max(self._blocked_until, self._next_at)
                    wait = max(0.05, target - now)
                else:
                    elapsed = max(0.0, now - self._updated_at)
                    self._tokens = min(
                        float(self.max_requests),
                        self._tokens + elapsed * self._refill_per_sec,
                    )
                    self._updated_at = now
                    if (now >= self._blocked_until
                            and now >= self._next_at
                            and self._tokens >= 1.0):
                        self._tokens -= 1.0
                        if self._recovery_spacing_sec > 0:
                            self._next_at = now + self._recovery_spacing_sec
                        return
                    target = max(self._blocked_until, self._next_at)
                    if self._tokens < 1.0:
                        target = max(
                            target,
                            now + (1.0 - self._tokens) / self._refill_per_sec,
                        )
                    wait = max(0.05, target - now)
            time.sleep(wait)

    def on_rate_limited(self, suggested_wait: float) -> float:
        """进入恢复模式并返回共享冷却秒数；同一批并发 429 只升档一次。"""
        with self._lock:
            now = time.monotonic()
            if self._last_rate_event <= 0.0 or now - self._last_rate_event > 5.0:
                if self._rate_event_count <= 0:
                    self._episode_started_at = now
                    self._first_success_after_rate_sec = None
                self._rate_event_count += 1
                self._last_rate_event = now
            self._success_after_rate = 0
            if not self.proactive:
                self._fast_paced = True
            # [2026-07-19 窗口标定] 自然恢复窗口实测 90~254.4s（典型约 194s），
            # 偶发 >260s；过早探测会续窗（30s 探测把 194s 拖到 306s）。
            # 非主动档地板从 120/240/360 调整为 210/285/390：首档覆盖自然窗口 p75，
            # 越界时按 +75/+105 阶梯追等，避免用 429 不断续窗。
            if self.proactive:
                recovery_floor = 70.0 if self._rate_event_count <= 1 else (
                    180.0 if self._rate_event_count == 2 else 300.0
                )
            else:
                recovery_floor = 210.0 if self._rate_event_count <= 1 else (
                    285.0 if self._rate_event_count == 2 else 390.0
                )
            self._tokens = 0.0
            self._updated_at = now
            if not self.proactive:
                # Suno 会按账号当前风险态动态收紧，固定间隔在干净长窗下
                # 仍可能撞 429。每个新限流周期把恢复后错峰再放慢 25%，
                # 上限30s；不再恢复回基准速度，避免同一单反复撞窗。
                self._recovery_spacing_sec = min(
                    30.0,
                    max(self.fast_spacing_sec, self._recovery_spacing_sec) * 1.25,
                )
            recovery_spacing = (
                self.window_sec / float(self.max_requests)
                if self.proactive else max(2.5, self.fast_spacing_sec)
            )
            self._recovery_spacing_sec = max(self._recovery_spacing_sec, recovery_spacing)
            cooldown = max(float(suggested_wait), recovery_floor)
            self._blocked_until = max(self._blocked_until, now + cooldown)
            self._next_at = max(self._next_at, self._blocked_until)
            return max(0.0, self._blocked_until - now)

    def on_submit_success(self) -> bool:
        """恢复窗后已形成新一批成功提交时，把退避级别归零。

        冷却升级只用于「边界仍然 429」；如果已经连续成功 4 个初始化请求，说明
        旧窗口确实滑走了。之后再次 429 是新的配额周期，必须从首档冷却重新计算。
        """
        with self._lock:
            if self._rate_event_count <= 0:
                return False
            self._success_after_rate += 1
            if (
                self._success_after_rate == 1
                and self._episode_started_at > 0
            ):
                self._first_success_after_rate_sec = max(
                    0.0,
                    time.monotonic() - self._episode_started_at,
                )
            if self._success_after_rate < 4:
                return False
            now = time.monotonic()
            self._rate_event_count = 0
            self._last_rate_event = 0.0
            self._success_after_rate = 0
            if self.proactive:
                self._recovery_spacing_sec = 0.0
            else:
                # 恢复后保留本轮学到的更慢错峰，不退回当前基准间隔。
                self._fast_paced = self.fast_spacing_sec > 0
                self._recovery_spacing_sec = max(
                    self.fast_spacing_sec, self._recovery_spacing_sec
                )
            self._blocked_until = min(self._blocked_until, now)
            self._next_at = min(self._next_at, now)
            return True

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "maxRequests": self.max_requests,
                "windowSec": round(self.window_sec, 3),
                "proactive": self.proactive,
                "fastSpacingSec": round(self.fast_spacing_sec, 3),
                "fastPaced": self._fast_paced,
                "availableTokens": round(self._tokens, 3),
                "recoverySpacingSec": round(self._recovery_spacing_sec, 3),
                "rateEvents": self._rate_event_count,
                "successAfterRate": self._success_after_rate,
                "firstSuccessAfterRateSec": (
                    round(self._first_success_after_rate_sec, 3)
                    if self._first_success_after_rate_sec is not None else None
                ),
            }


_SUBMIT_QUOTA_ENABLED = os.environ.get("SUNO_SUBMIT_QUOTA_GATE", "0") != "0"
_SUBMIT_QUOTA_GATE = SubmitQuotaGate(
    max_requests=int(os.environ.get("SUNO_SUBMIT_WINDOW_MAX", "5")),
    window_sec=float(os.environ.get("SUNO_SUBMIT_WINDOW_SEC", "60")),
    proactive=_SUBMIT_QUOTA_ENABLED,
    fast_spacing_sec=float(os.environ.get("SUNO_FAST_SUBMIT_SPACING_SEC", "0")),
)
# 对齐朋友 Win 3.1 的默认快速路径：固定 2 个提交 lane，不在每次 init 前
# 人为塞入固定间隔；真撞 429 时才按 submit/process/global 对应桶短暂冷却。
# 只有显式设 SUNO_SUBMIT_QUOTA_GATE=1 才启用旧的主动配额闸门。


def _rate_limit_bucket(method: str, path: str) -> str:
    if path == "/api/uploads/audio/":
        return "submit"
    if "/upload-finish/" in path:
        return "finish"
    if path.startswith("/api/uploads/audio/") or (
            path.startswith("/api/gen/") and path.endswith("/set_metadata/")):
        return "process"
    return "global"


def _explicit_rate_conflict(raw: str) -> bool:
    """409 只依据错误字段的明确限流语义，不从标题等任意响应内容推断。"""
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        value = raw

    def messages(item: Any, depth: int = 0) -> List[str]:
        if isinstance(item, str):
            return [item]
        if isinstance(item, dict) and depth < 3:
            return [text for key in ("error", "errorCode", "code", "message", "detail")
                    for text in messages(item.get(key), depth + 1)]
        return []

    for message in messages(value):
        if re.search(r"\bnot\s+(?:a\s+)?(?:rate[\s_-]*limit|too[\s_-]+many)|并非限流|不是限流", message, re.I):
            continue
        if re.search(r"too[\s_-]+many[\s_-]+requests|\brate[\s_-]*limit(?:ed|ing)?(?:[\s_-]+exceeded)?\b|请求过于频繁|触发限流", message, re.I):
            return True
    return False


def wait_rate_bucket(bucket: str = "global") -> Optional[Any]:
    """请求前等对应桶。

    429 冷却结束时不能让所有线程在同一毫秒同时探测；真机已捕到
    两个 submit lane 成对撞 429。恢复期同一桶只允许一条在途探针，连续
    _RATE_RECOVERY_PROBES（默认2）个探测成功后才取消；正常期仍保留
    Win 3.1 的双 lane，不加固定慢速。

    返回带代次与唯一租约的恢复探针。429 前已经在途的旧请求
    会返回 None，因此它们即使稍后成功，也不能误把刚关闭的窗口重新放开。
    """
    if os.environ.get("SUNO_NO_RATE") == "1":
        return None
    while True:
        with _RATE_LIMIT_LOCK:
            now = time.monotonic()
            global_until = _RATE_LIMIT_MONOTONIC_UNTIL.get("global", 0.0)
            bucket_until = _RATE_LIMIT_MONOTONIC_UNTIL.get(bucket, 0.0)
            recovery_buckets = [key for key in dict.fromkeys(("global", bucket))
                                if key in _RATE_LIMIT_RECOVERING]
            until = max(global_until, bucket_until)
            if now < until:
                gap = until - now
            elif recovery_buckets:
                next_at = max(_RATE_LIMIT_NEXT_PROBE_AT.get(key, 0.0)
                              for key in recovery_buckets)
                if any(key in _RATE_LIMIT_INFLIGHT for key in recovery_buckets):
                    gap = 0.05
                elif now >= next_at:
                    lease = uuid.uuid4().hex
                    probes = []
                    for key in recovery_buckets:
                        epoch = int(_RATE_LIMIT_EPOCH.get(key, 0))
                        _RATE_LIMIT_INFLIGHT[key] = (epoch, lease)
                        _RATE_LIMIT_NEXT_PROBE_AT[key] = now + (
                            0.75 if key in ("submit", "global") else 0.35)
                        probes.append((key, epoch, lease))
                    return tuple(probes)
                else:
                    gap = next_at - now
            else:
                return None
        if gap > 0.01:
            # 超长 Retry-After 也保留完整截止时间，只把每次休眠拆小，避免
            # 系统 sleep 参数溢出；醒来仍需重新验证单调截止时间。
            time.sleep(min(gap, 60.0))


def apply_rate_bucket(wait_sec: float, bucket: str = "global") -> float:
    """撞 429 后：把该桶冷却截止时间推到 now + wait_sec，同桶其它线程都会等它。"""
    with _RATE_LIMIT_LOCK:
        now = time.monotonic()
        wall_now = time.time()
        until = max(_RATE_LIMIT_MONOTONIC_UNTIL.get(bucket, 0.0), now + wait_sec)
        _RATE_LIMIT_MONOTONIC_UNTIL[bucket] = until
        _RATE_LIMIT_UNTIL[bucket] = wall_now + max(0.0, until - now)
        _RATE_LIMIT_RECOVERING.add(bucket)
        _RATE_LIMIT_RECOVERY_SUCCESSES[bucket] = 0
        _RATE_LIMIT_EPOCH[bucket] = int(_RATE_LIMIT_EPOCH.get(bucket, 0)) + 1
        _RATE_LIMIT_NEXT_PROBE_AT[bucket] = max(
            _RATE_LIMIT_NEXT_PROBE_AT.get(bucket, 0.0), until
        )
        shared_until = max(until, _RATE_LIMIT_MONOTONIC_UNTIL.get("global", 0.0))
        return wall_now + max(0.0, shared_until - now)


def release_rate_probe(probe: Optional[Any], successful: bool = False) -> None:
    """所有退出路径释放自己的租约，绝不释放另一个请求或新代租约。"""
    if not probe:
        return
    with _RATE_LIMIT_LOCK:
        for bucket, epoch, lease in probe:
            if _RATE_LIMIT_INFLIGHT.get(bucket) == (epoch, lease):
                _RATE_LIMIT_INFLIGHT.pop(bucket, None)
                if (not successful and bucket in _RATE_LIMIT_RECOVERING
                        and int(_RATE_LIMIT_EPOCH.get(bucket, 0)) == epoch):
                    _RATE_LIMIT_RECOVERY_SUCCESSES[bucket] = 0


def clear_rate_bucket(probe: Optional[Any]) -> Optional[str]:
    """连续 _RATE_RECOVERY_PROBES（默认2）个同代恢复探针成功后，回到正常双 lane/并发处理。"""
    if not probe:
        return None
    recovered = None
    with _RATE_LIMIT_LOCK:
        for bucket, epoch, lease in probe:
            if (_RATE_LIMIT_INFLIGHT.get(bucket) != (epoch, lease)
                    or bucket not in _RATE_LIMIT_RECOVERING
                    or int(_RATE_LIMIT_EPOCH.get(bucket, 0)) != epoch):
                continue
            successes = int(_RATE_LIMIT_RECOVERY_SUCCESSES.get(bucket, 0)) + 1
            _RATE_LIMIT_RECOVERY_SUCCESSES[bucket] = successes
            if successes < max(1, _RATE_RECOVERY_PROBES):
                continue
            _RATE_LIMIT_RECOVERING.discard(bucket)
            _RATE_LIMIT_UNTIL[bucket] = 0.0
            _RATE_LIMIT_MONOTONIC_UNTIL[bucket] = 0.0
            _RATE_LIMIT_NEXT_PROBE_AT[bucket] = 0.0
            _RATE_LIMIT_RECOVERY_SUCCESSES[bucket] = 0
            recovered = str(bucket)
    return recovered


class ProcessPollGate:
    """状态查询全局错开 0.75–0.85 秒，降低轮询总请求量。

    Win 3.1 原值是 0.20–0.30 秒；当前账号真机每轮都会在约 20 秒后触发
    process 429。把全局查询压到约 1.25 次/秒只增加少量完成发现延迟，却能
    避免 45–64 秒的整桶关闭，实际整曲更快。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._next_at = 0.0

    def wait_turn(self, lane_key: Any) -> None:
        with self._lock:
            now = time.monotonic()
            target = max(now, self._next_at)
            jitter = (abs(hash(str(lane_key))) % 101) / 1000.0
            base_gap = max(
                0.2,
                float(os.environ.get("SUNO_PROCESS_POLL_GATE_SEC", "0.75")),
            )
            self._next_at = target + base_gap + jitter
        delay = target - now
        if delay > 0.01:
            time.sleep(delay)


_PROCESS_POLL_GATE = ProcessPollGate()


class UploadThrottle:
    """对齐朋友 Win 3.1 的 429 自适应并发。

    submit 429 只暂停提交，不拖慢已经进入处理阶段的片段；process/global 429
    才把总在途 6 降到 4、轮询增加 1 秒，连续成功 3 段恢复。"""

    def __init__(self, initial_concurrency: int):
        self._lock = threading.Lock()
        self._max_concurrency = max(1, min(6, int(initial_concurrency)))
        self._poll_ms = 1200
        self._min_poll_ms = 1200
        self._success_streak = 0
        self._rate_events = 0
        self._rate_buckets: set = set()
        self._restore_concurrency = self._max_concurrency
        self._restore_poll_ms = self._poll_ms

    @property
    def max_concurrency(self) -> int:
        with self._lock:
            return self._max_concurrency

    @property
    def process_poll_ms(self) -> int:
        with self._lock:
            return self._poll_ms if self._rate_events else 1200

    def on_success(self) -> None:
        with self._lock:
            self._success_streak += 1
            if self._rate_events:
                if self._success_streak >= 3:
                    self._max_concurrency = self._restore_concurrency
                    self._poll_ms = self._restore_poll_ms
                    self._rate_events = 0
                    self._rate_buckets.clear()
                    self._success_streak = 0
                    log(f"[限流恢复] 连续成功3段，并发恢复到 {self._max_concurrency}、轮询回 {self._poll_ms}ms")
            elif self._success_streak >= 8:
                if self._poll_ms > self._min_poll_ms:
                    self._poll_ms = max(self._min_poll_ms, self._poll_ms - 300)
                self._success_streak = 0

    def on_rate_limit(self, bucket: str = "global") -> None:
        with self._lock:
            first_in = self._rate_events == 0
            first_bucket = bucket not in self._rate_buckets
            self._rate_events += 1
            self._rate_buckets.add(bucket)
            if first_in:
                self._restore_concurrency = self._max_concurrency
                self._restore_poll_ms = self._poll_ms
                self._success_streak = 0
            if bucket in ("process", "global") and self._max_concurrency > 4:
                self._max_concurrency = 4
            if first_bucket and bucket in ("process", "global"):
                self._poll_ms = min(10000, self._poll_ms + 1000)
            if bucket == "submit":
                log(f"[限流] Suno 429（submit桶）→ 仅冷却提交，处理并发保持 {self._max_concurrency}、轮询保持 {self._poll_ms}ms")
            else:
                log(f"[限流] Suno 429（{bucket}桶）→ 总并发降到 {self._max_concurrency}、轮询拉到 {self._poll_ms}ms")


_UPLOAD_THROTTLE: Optional["UploadThrottle"] = None   # 每次上传任务设一个（全局，供 api() 撞 429 时通知）


class AdaptiveSubmitGate:
    """[移植自2.3.2] upload_all 的自适应并发爬坡（submit lane ramp）。
    2.3.2 用 submit/process 两个独立线程池，submit lane 从 2 起步、连续成功爬到 4→6、报错降回 3。
    我们的 work() 把 submit+轮询合在一条线程里、且要支持递归重切，拆两池风险大；这里改成等价的
    "提交准入闸门"：并发进入【上传初始化+S3直传】阶段的线程数受这个动态上限约束，
    连续 2 次提交成功就升档（2→4→6，按总并发上限封顶），一报错立即降回 3（并发<4 时降回 2）。
    轮询/等 Suno 处理阶段不受此限（那是纯等待，不是给 Suno 的请求压力来源）。"""

    def __init__(self, max_concurrency: int):
        self.max = max(1, int(max_concurrency))
        self.adaptive = self.max >= 3
        self.limit = min(2, self.max) if self.adaptive else self.max
        self.streak = 0
        self.active = 0
        self.lock = threading.Condition()

    def acquire(self) -> None:
        with self.lock:
            while self.active >= self.limit:
                self.lock.wait(timeout=0.5)
            self.active += 1

    def release(self) -> None:
        with self.lock:
            self.active = max(0, self.active - 1)
            self.lock.notify_all()

    def on_submit_success(self) -> None:
        if not self.adaptive:
            return
        with self.lock:
            self.streak += 1
            if self.limit < self.max and self.streak >= 2:
                if self.limit <= 2:
                    nxt = min(4, self.max)
                elif self.limit < 6:
                    nxt = min(6, self.max)
                else:
                    nxt = min(self.limit + 1, self.max)
                if nxt != self.limit:
                    self.limit = nxt
                    log(f"[上传] 片段连续通过，提交并发升到 {self.limit} 条")
                self.streak = 0
                self.lock.notify_all()

    def on_submit_error(self) -> None:
        if not self.adaptive:
            return
        with self.lock:
            fallback = 3 if self.max >= 4 else 2
            if self.limit != fallback:
                self.limit = fallback
                log(f"[上传] 提交报错，提交并发降回 {self.limit} 条")
            self.streak = 0
            self.lock.notify_all()


# [对齐 Win 3.1] Browser-Token / Device-Id 生成——与 Win 3.1 上传逻辑一字不差。
def _now_ms() -> int:
    return int(time.time() * 1000)


def browser_token() -> str:
    """对齐 Win 3.1：base64(紧凑JSON{timestamp}) 再包一层 {"token":"..."}。"""
    inner = json.dumps({"timestamp": _now_ms()}, separators=(",", ":")).encode()
    return json.dumps({"token": base64.b64encode(inner).decode()}, separators=(",", ":"))


def clean_device_id(s: str) -> str:
    """对齐 Win 3.1：Device-Id 值只保留字母、数字、连字符。"""
    return re.sub(r"[^a-zA-Z0-9-]", "", s or "")


class SunoClient:
    def __init__(self, token: str, device_id: str = ""):
        self.token = token
        self.device_id = clean_device_id(device_id)
        self.session = requests.Session() if requests is not None else None
        # [移植自2.3.2] SunoClient._auth_lock：401 热刷新时防并发重复刷同一个 token。
        self._auth_lock = threading.Lock()
        self._metrics_lock = threading.Lock()
        self._rate_episode_started: Dict[str, float] = {}
        self._metrics: Dict[str, Any] = {
            "apiAttempts": 0,
            "submitAttempts": 0,
            "initAttempts": 0,
            "initSuccess": 0,
            "finishAttempts": 0,
            "finishSuccess": 0,
            "processAttempts": 0,
            "globalAttempts": 0,
            "http429": 0,
            "submit429": 0,
            "process429": 0,
            "global429": 0,
            "init429": 0,
            "finish429": 0,
            "segmentUploadAttempts": 0,
            "segmentSuccess": 0,
            "policyRecuts": 0,
            "policyProbeParents": 0,
            "policyProbeBlocks": 0,
            "policyBypassParents": 0,
            "transientOuterRetries": 0,
            "authRefreshRequests": 0,
            "authRefreshSuccess": 0,
            "networkRetryCount": 0,
            "networkFailureElapsedSeconds": 0.0,
            "networkBackoffSeconds": 0.0,
            "rateCooldownScheduledSeconds": 0.0,
        }

    def metric_inc(self, key: str, amount: int = 1) -> None:
        with self._metrics_lock:
            self._metrics[key] = int(self._metrics.get(key, 0)) + int(amount)

    def metric_add_seconds(self, key: str, seconds: float) -> None:
        with self._metrics_lock:
            self._metrics[key] = round(float(self._metrics.get(key, 0.0)) + max(0.0, float(seconds)), 3)

    def metric_start_rate_episode(self, bucket: str) -> None:
        with self._metrics_lock:
            is_new_episode = bucket not in self._rate_episode_started
            self._rate_episode_started.setdefault(bucket, time.monotonic())
        if is_new_episode:
            # 新限流周期：init 阶梯等待从首档重新计算（旧窗口确实滑走了）
            _rate_init_tier_reset(bucket)

    def metric_end_rate_episode(self, bucket: str) -> Optional[float]:
        with self._metrics_lock:
            started = self._rate_episode_started.pop(bucket, None)
            if started is None:
                return None
            elapsed = max(0.0, time.monotonic() - started)
            self._metrics[f"{bucket}LastRecoverySeconds"] = round(elapsed, 3)
            self._metrics[f"{bucket}MaxRecoverySeconds"] = round(max(
                float(self._metrics.get(f"{bucket}MaxRecoverySeconds", 0.0)), elapsed
            ), 3)
            self._metrics[f"{bucket}RecoveryEpisodes"] = int(
                self._metrics.get(f"{bucket}RecoveryEpisodes", 0)
            ) + 1
            return elapsed

    def metrics_snapshot(self) -> Dict[str, Any]:
        with self._metrics_lock:
            result: Dict[str, Any] = dict(self._metrics)
        result["submitGateEnabled"] = _SUBMIT_QUOTA_ENABLED
        result["submitGate"] = _SUBMIT_QUOTA_GATE.snapshot()
        result["httpTransport"] = "requests-session" if self.session is not None else "urllib"
        return result

    def _request_active_token_refresh(self) -> None:
        """请求本机登录源按需续期；不继承外网代理，也不跟随重定向。"""
        self.metric_inc("authRefreshRequests")
        port = int(os.environ.get("JINYIN_PORT") or "23940")
        payload = json.dumps({"reason": "backend-401"}).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/refresh-token",
            data=payload,
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with manual_upgrade.loopback_open(req, timeout=35) as resp:
                raw_bytes = resp.read(16_385)
                if len(raw_bytes) > 16_384:
                    raise ValueError("oversized local refresh response")
                raw = raw_bytes.decode("utf-8", errors="replace")
                data = json.loads(raw) if raw else {}
                if resp.status == 200 and isinstance(data, dict) and data.get("ok") is True:
                    self.metric_inc("authRefreshSuccess")
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            exc.close()
            log(f"[登录] 主动刷新请求未完成，回退为读取现有登录态（本机 HTTP {status}）")
        except Exception as exc:
            # 本机错误也不能回显原始地址、响应、代理凭据或登录状态。
            log(f"[登录] 主动刷新请求未完成，回退为读取现有登录态（{type(exc).__name__}）")

    def _refresh_token(self, stale_token: str) -> bool:
        """[移植自2.3.2] token_refresh：401 时重新读取登录态换 token 继续。
        我们的登录模型 = App 内置登录持续把最新 token 写进 TOKEN_FILE，这里"重新读登录态" = 重读 TOKEN_FILE
        （不是 2.3.2 的 CDP 浏览器导出）。带 _auth_lock 防并发重复刷：只有仍持有过期 token 的线程才去重读，
        已被别的线程刷新过就直接复用。返回是否换到了可用的新 token。"""
        with self._auth_lock:
            if self.token != stale_token:
                return True  # 已被别的线程刷新过，直接复用
            self._request_active_token_refresh()
            data = read_json(TOKEN_FILE, {}) or {}
            new_token = str(data.get("token") or "")
            same_account = (
                suno_session.subject(suno_session.claims(stale_token))
                == suno_session.subject(suno_session.claims(new_token))
            )
            if new_token != stale_token and same_account and suno_session.validate(new_token)[0]:
                self.token = new_token
                self.device_id = clean_device_id(str(data.get("deviceId") or self.device_id))
                log("[登录] 检测到 401，已重新读取登录态，继续上传")
                return True
            return False

    def api(self, method: str, path: str, body: Optional[Dict[str, Any]] = None, timeout: int = 90) -> Dict[str, Any]:
        cleanup_control = getattr(self, "cleanup_control", None)
        if cleanup_control is not None:
            cleanup_control.before_request()
            current_login = cleanup_protocol.read(cleanup_control.token_path)
            if cleanup_protocol.token_account(current_login) != cleanup_control.account:
                raise cleanup_protocol.CleanupStopped("account_changed")
            self.token = str(current_login["token"])
            self.device_id = clean_device_id(str(current_login.get("deviceId") or self.device_id))
            timeout = min(timeout, 20)
        _guard("check_api")  # Suno HTTP 请求前多点校验（软模式失败不拦）
        url = API + path
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        # [移植自2.3.2] api 内置重试循环：429 读 Retry-After 退避、5xx 退避重试、401 热刷新换 token 继续。
        refreshed_auth = False
        last_http: Optional[urllib.error.HTTPError] = None
        last_raw = ""
        bucket = _rate_limit_bucket(method, path)   # [对齐3.1] 按接口分 submit/process/global 桶限流
        is_init = path == "/api/uploads/audio/"
        is_finish = "/upload-finish/" in path
        # 真机证据显示 429 全部发生在 init，finish 为 0 次；二者必须分桶，
        # 否则 init 关窗会把已经传完 S3 的 finish 也无端堵住。
        rate_key = bucket
        for attempt in range(12):
            self.metric_inc("apiAttempts")
            self.metric_inc(f"{bucket}Attempts")
            if is_init:
                self.metric_inc("initAttempts")
            elif is_finish:
                self.metric_inc("finishAttempts")
            request_token = self.token
            headers = {
                "Authorization": "Bearer " + request_token,
                # 对齐 Win 3.1：Browser-Token = base64(JSON{timestamp}) 包一层，而非直接塞 raw token
                "Browser-Token": browser_token(),
                "Origin": "https://suno.com",
                "Referer": "https://suno.com/studio",
                # 对齐 Win 3.1 基线：完整真 Chrome UA（残缺"Mozilla/5.0"是风控最易挑的特征）
                "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                               "AppleWebKit/537.36 (KHTML, like Gecko) "
                               "Chrome/136.0.0.0 Safari/537.36"),
                "Accept": "application/json, text/plain, */*",
            }
            # 对齐 Win 3.1：Studio API 只发 Bearer，不发 Cookie 头（旧实现多带的 Cookie 已删）
            if self.device_id:
                headers["Device-Id"] = self.device_id   # 对齐 Win 3.1 头名（值已在构造时 clean）
            if data is not None:
                headers["Content-Type"] = "application/json"
            req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
            recovery_probe = None
            probe_succeeded = False
            try:
                if is_init:
                    _SUBMIT_REQUEST_PACER.acquire()
                # 默认快速路径没有固定间隔；仅显式开启稳妥模式时限制 init。
                if is_init and _SUBMIT_QUOTA_ENABLED:
                    _SUBMIT_QUOTA_GATE.acquire()
                # 本地排队可能持续数秒；排完后再核对共享冷却，不能拿着旧通行
                # 结果在另一条线程刚触发 429 的窗口内发送请求。
                recovery_probe = wait_rate_bucket(rate_key)
                if self.session is not None:
                    request_started = time.monotonic()
                    try:
                        response = self.session.request(
                            method.upper(), url, headers=headers, data=data, timeout=timeout
                        )
                    except requests.RequestException as net_exc:  # type: ignore[union-attr]
                        if cleanup_control is not None:
                            raise cleanup_protocol.CleanupStopped("request_failed") from net_exc
                        failed_elapsed = time.monotonic() - request_started
                        wait = min(60.0, 3.0 + attempt * 6.0)
                        self.metric_inc("networkRetryCount")
                        self.metric_add_seconds("networkFailureElapsedSeconds", failed_elapsed)
                        self.metric_add_seconds("networkBackoffSeconds", wait)
                        log(
                            f"[网络重试] {method} {path} -> "
                            # requests 的代理解析错误可能包含完整 user:password
                            # URL；保留异常类型，绝不把异常原文写入任务日志。
                            f"{type(net_exc).__name__}；{wait:.1f} 秒后重试"
                        )
                        time.sleep(wait)
                        continue
                    raw = response.text or ""
                    if not response.ok:
                        # 统一转成旧分支已处理的 HTTPError，保持
                        # 401/429/5xx 的刷新、证据与退避行为完全一致。
                        raise urllib.error.HTTPError(
                            url,
                            int(response.status_code),
                            str(response.reason or "HTTP error"),
                            response.headers,
                            io.BytesIO(raw.encode("utf-8", errors="replace")),
                        )
                else:
                    with urllib.request.urlopen(req, timeout=timeout) as resp:
                        raw = resp.read().decode("utf-8", errors="replace")
                # HTTP 200 并不等于 API 调用成功；先完整解析，再累计恢复成功。
                # 非 JSON 等异常由 finally 释放租约并清零本代连续成功计数。
                parsed = json.loads(raw) if raw else {}
                recovered_bucket = clear_rate_bucket(recovery_probe)
                probe_succeeded = True
                if is_init:
                    _SUBMIT_REQUEST_PACER.on_success()
                if recovered_bucket:
                    recovered_sec = self.metric_end_rate_episode(recovered_bucket)
                    if recovered_sec is not None:
                        log(
                            f"[限流恢复] {recovered_bucket}桶连续{_RATE_RECOVERY_PROBES}次探测成功，"
                            f"在 {recovered_sec:.1f} 秒后稳定放行"
                        )
                        _append_rate_episode_log({
                            "event": "recovered",
                            "bucket": recovered_bucket,
                            "recoverySec": round(float(recovered_sec), 3),
                        })
                if is_init:
                    self.metric_inc("initSuccess")
                    if _SUBMIT_QUOTA_ENABLED and _SUBMIT_QUOTA_GATE.on_submit_success():
                        log("[限流恢复] 已连续成功创建 4 个上传，恢复常态错峰")
                elif is_finish:
                    self.metric_inc("finishSuccess")
                return parsed
            except urllib.error.HTTPError as exc:
                try:
                    raw = exc.read().decode("utf-8", errors="replace")
                finally:
                    exc.close()
                last_http, last_raw = exc, raw
                explicit_rate_conflict = exc.code == 409 and _explicit_rate_conflict(raw)
                if cleanup_control is not None:
                    reason = "rate_limited" if explicit_rate_conflict else _CLEANUP_GLOBAL_FAILURES.get(exc.code, "")
                    if reason:
                        if reason == "rate_limited":
                            cleanup_control.retry_after = max(cleanup_protocol.RATE_LIMIT_FALLBACK,
                                parse_retry_after(exc.headers.get("Retry-After") if exc.headers else None) or 0)
                        raise cleanup_protocol.CleanupStopped(reason) from exc
                    # 清理不复用上传的长退避，也不在响应丢失后重新提交删除。
                    raise RuntimeError(f"{method} {path} -> {exc.code}") from exc
                if exc.code == 429 or explicit_rate_conflict:
                    self.metric_start_rate_episode(rate_key)
                    metric_status = "429" if exc.code == 429 else "409RateLimited"
                    self.metric_inc("http" + metric_status)
                    self.metric_inc(f"{bucket}{metric_status}")
                    if path == "/api/uploads/audio/":
                        self.metric_inc("init" + metric_status)
                    elif "/upload-finish/" in path:
                        self.metric_inc("finish" + metric_status)
                    # 只保留不含凭证的限流证据，用于判断 Suno 是否公开窗口大小、
                    # 剩余配额或恢复秒数。Authorization/Cookie 等请求信息绝不落盘。
                    rate_headers: Dict[str, str] = {}
                    for key, value in (exc.headers.items() if exc.headers else []):
                        low_key = str(key).lower()
                        if (
                            "ratelimit" in low_key
                            or low_key in {
                                "retry-after", "date", "server", "via",
                                "cf-ray", "x-request-id", "x-correlation-id",
                                "x-envoy-upstream-service-time",
                            }
                        ):
                            rate_headers[str(key)] = str(value)
                    log("[限流证据] " + json.dumps({
                        "observedAtMs": int(time.time() * 1000),
                        "method": method.upper(),
                        "path": path,
                        "bucket": bucket,
                        "headers": rate_headers,
                        "body": raw[:240],
                    }, ensure_ascii=False, sort_keys=True))
                    # [2026-07-19 窗口标定] init 撞 429 改阶梯安静等待：
                    # 首档 SUNO_429_MAX_WAIT_SEC（默认210s，覆盖自然恢复窗口 p75；
                    # 自然窗口实测 90~254.4s、典型约 194s、偶发 >260s），
                    # 首探仍 429 → 第二档 +75s（默认 SUNO_429_STEP2_SEC），
                    # 再失败 → 第三档 +105s（默认 SUNO_429_STEP3_SEC），之后循环；
                    # 探测间隔永不小于 SUNO_429_MIN_PROBE_GAP_SEC（默认45s）——
                    # 真机证明 30s 密集探测会续窗（194s→306s），不做密集探测。
                    retry_after = exc.headers.get("Retry-After") if exc.headers else None
                    server_wait = parse_retry_after(retry_after)
                    max_wait = max(1.0, float(os.environ.get("SUNO_429_MAX_WAIT_SEC", "210")))
                    init_tier = -1
                    if is_init:
                        init_tier = _rate_init_tier(rate_key)
                        if init_tier <= 0:
                            step_wait = max_wait
                        elif init_tier == 1:
                            step_wait = max(1.0, float(os.environ.get("SUNO_429_STEP2_SEC", "75")))
                        else:
                            step_wait = max(1.0, float(os.environ.get("SUNO_429_STEP3_SEC", "105")))
                        min_probe_gap = max(
                            1.0, float(os.environ.get("SUNO_429_MIN_PROBE_GAP_SEC", "45"))
                        )
                        wait = max(server_wait, min_probe_gap, step_wait)
                    else:
                        wait = max(server_wait, min(max_wait, 5.0 + attempt * 8.0))
                    if is_init:
                        _SUBMIT_REQUEST_PACER.on_rate_limit()
                        if _SUBMIT_QUOTA_ENABLED:
                            # 仅手动开启的稳妥模式保留主动配额闸门。
                            wait = _SUBMIT_QUOTA_GATE.on_rate_limited(wait)
                    self.metric_add_seconds("rateCooldownScheduledSeconds", wait)
                    retry_at = apply_rate_bucket(wait, rate_key)
                    safe_event = normalize_rate_event({
                        "event": "suno-rate-limit", "schema": 1,
                        "httpStatus": int(exc.code), "retryAt": retry_at,
                        "autoRetryScheduled": attempt < 11,
                        "retryAfterPresent": retry_after is not None,
                        "waitSource": "server" if server_wait > 0 else "client",
                        "stage": ("upload" if bucket in ("submit", "finish") else
                                  "processing" if bucket == "process" else "service"),
                    })
                    if safe_event:
                        log(json.dumps(safe_event, ensure_ascii=False, sort_keys=True))
                    if _UPLOAD_THROTTLE is not None:
                        _UPLOAD_THROTTLE.on_rate_limit(bucket)   # [3.1核心] 撞429 → 降总并发6→4 + 拉长轮询，给Suno喘息
                    gate_note = (
                        f"；提交恢复窗口={json.dumps(_SUBMIT_QUOTA_GATE.snapshot(), ensure_ascii=False)}"
                        if bucket == "submit" and _SUBMIT_QUOTA_ENABLED else ""
                    )
                    log(f"[限流] {method} {path}（{bucket}桶）撞 {exc.code}，3.1快速冷却 {wait:.1f} 秒{gate_note}")
                    if is_init:
                        _append_rate_episode_log({
                            "event": "init429",
                            "bucket": bucket,
                            "tier": max(0, init_tier),
                            "waitSec": round(float(wait), 3),
                            "path": path,
                        })
                    # 下一次迭代由共享单调闸门等到真实截止，而非各线程各睡一段。
                    continue
                if exc.code == 401 and not refreshed_auth:
                    # [移植自2.3.2] 401 热刷新：重读 TOKEN_FILE 换 token 继续，不再直接终止整单。
                    if self._refresh_token(request_token):
                        refreshed_auth = True
                        time.sleep(1.0)
                        continue
                    log(json.dumps({"event": "suno-upload-retry-disabled", "schema": 1,
                                    "reason": "login_expired"}))
                    raise UploadAuthError(
                        "Suno 登录已过期或无效（接口返回 401）。"
                        "请在风聆Studio里点「登录 Suno」重新登录后再上传。"
                        f"接口：{method} {path}；返回：{raw[:300]}"
                    ) from exc
                if exc.code == 401:
                    log(json.dumps({"event": "suno-upload-retry-disabled", "schema": 1,
                                    "reason": "login_expired"}))
                    raise UploadAuthError(
                        "Suno 登录已过期或无效（接口返回 401）。"
                        "请在风聆Studio里点「登录 Suno」重新登录后再上传。"
                        f"接口：{method} {path}；返回：{raw[:300]}"
                    ) from exc
                if exc.code in (500, 502, 503, 504) and attempt < 4:
                    # [移植自2.3.2] 5xx 退避重试 min(30, 2+attempt*3)。
                    wait = min(30.0, 2.0 + attempt * 3.0)
                    log(f"[重试] {method} {path} 服务端 {exc.code}，退避 {wait:.1f} 秒后重试")
                    time.sleep(wait)
                    continue
                if exc.code == 403:
                    log(json.dumps({"event": "suno-upload-retry-disabled", "schema": 1,
                                    "reason": "access_denied"}))
                raise RuntimeError(f"{method} {path} -> {exc.code}: {raw[:500]}") from exc
            finally:
                release_rate_probe(recovery_probe, successful=probe_succeeded)
        # 循环耗尽（一直 429/5xx）：抛出最后一次错误，交由外层 retry_call/work 处理
        if last_http is not None:
            raise RuntimeError(f"{method} {path} -> {last_http.code}: {last_raw[:500]}") from last_http
        raise RuntimeError(f"{method} {path} -> 重试耗尽")


def multipart_post(url: str, fields: Dict[str, Any], file_path: pathlib.Path, file_name: str, mime: str, timeout: int = 300) -> int:
    """[移植自2.3.2] prepare_upload 内的 S3 直传重试：S3 端 5xx/429/网络抖动最多重试 8 次，
    退避 min(45, 4+attempt*6)。S3 直传瞬时失败很常见（RequestTimeout/连接抖动），本地就近多刷几次
    比让整段回退更划算。boundary 与文件体只构造一次、每次重发。"""
    boundary = "----JinyinStudioDev" + uuid.uuid4().hex
    chunks: List[bytes] = []
    for key, value in (fields or {}).items():
        chunks.append(f"--{boundary}\r\n".encode())
        chunks.append(f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode())
        chunks.append(str(value).encode())
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}\r\n".encode())
    chunks.append(f'Content-Disposition: form-data; name="file"; filename="{file_name}"\r\n'.encode())
    chunks.append(f"Content-Type: {mime}\r\n\r\n".encode())
    chunks.append(file_path.read_bytes())
    chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    data = b"".join(chunks)
    last_err = ""
    for attempt in range(8):
        req = urllib.request.Request(url, data=data, method="POST", headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status
        except urllib.error.HTTPError as exc:
            last_err = f"{exc.code} {exc.reason}"
            # 4xx（非 429）多为永久错误，别白刷 8 次；5xx/429 才退避重试。
            if exc.code not in (429, 500, 502, 503, 504) or attempt >= 7:
                # 归一化成 "-> 500" 形式，让 is_transient_error/work 能识别 S3 端 5xx/429 并重试/切碎
                raise RuntimeError(f"临时存储上传 -> {exc.code}: {exc.reason}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            if attempt >= 7:
                raise RuntimeError(f"临时存储上传 -> 网络错误: {exc}") from exc
        wait = min(45.0, 4.0 + attempt * 6.0)
        log(f"[上传] S3 直传第 {attempt + 1}/8 次失败（{last_err[:120]}），退避 {wait:.1f} 秒后重试")
        time.sleep(wait)
    raise RuntimeError(f"临时存储上传 -> S3 直传重试耗尽: {last_err}")


def is_transient_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(
        marker in msg
        for marker in [
            "-> 429",
            "-> 500",
            "-> 502",
            "-> 503",
            "-> 504",
            "timed out",
            "timeout",
            "connection reset",
            "temporarily unavailable",
            "remote end closed",
            "urlopen error",
            "unexpected_eof",
            "eof occurred in violation of protocol",
            "ssl:",
            "临时存储上传 -> 网络错误",
            "临时存储上传 -> s3 直传重试耗尽",
            # S3 预签名地址会过期；403 需要回到 init 重新申请地址，不是永久拒绝。
            "临时存储上传 -> 403",
        ]
    )


def is_processing_not_ready_error(exc: Exception) -> bool:
    """Suno 处理状态端点的短暂 404：刚 finish 时记录尚未可见，应继续轮询。"""
    msg = str(exc).lower()
    return (
        "get /api/uploads/audio/" in msg
        and "-> 404" in msg
    )


def is_lyrics_copyright_error(exc: Exception) -> bool:
    """Suno 的【歌词版权】拦截（与音频指纹 audible_magic 不同的另一道关）。
    特征是 error_type=upload_failure_lyrics_copyright / 'copyrighted lyrics'。
    实测此检测有随机性：同一段重试常能过；持续被拦则需把整句歌词切断（见 work 的补救）。"""
    msg = str(exc).lower()
    return "lyrics_copyright" in msg or "copyrighted lyrics" in msg or "upload_failure_lyrics" in msg


def is_too_short_error(exc: Exception) -> bool:
    """Suno 上传时长过短拒绝（最短约 6 秒，更短的会 too_short）。切碎补救的硬下限。"""
    msg = str(exc).lower()
    return "too short" in msg or "duration_short" in msg or "minimum duration" in msg


# 歌词版权补救：对半切断歌词时，子段不再小于此值（Suno 会把短段补静音到 6.6s，太碎会 too_short）。
# 歌词检测可在 4~5 秒父段上稳定命中；旧值 2.5 导致小于 5 秒时不切，
# 反而把同一必败文件原样硬刷 3 次。允许歌词专用递归切到约 0.8~1.6 秒。
MIN_LYRIC_PIECE_SEC = 0.8


def retry_call(label: str, func, attempts: int = 3):
    last_exc: Optional[Exception] = None
    for attempt in range(1, attempts + 1):
        try:
            return func()
        except Exception as exc:
            last_exc = exc
            if attempt >= attempts or not is_transient_error(exc):
                raise
            wait = min(12, attempt * 3)
            log(f"[重试] {label} 暂时失败 {attempt}/{attempts}：{exc}；等待 {wait} 秒后再试")
            time.sleep(wait)
    if last_exc:
        raise last_exc
    raise RuntimeError(f"{label} 失败")


def upload_failure_message(status_payload: Dict[str, Any], seg: Segment, total: int) -> str:
    error_type = str(status_payload.get("error_type") or "")
    error_message = str(status_payload.get("error_message") or "")
    if error_type == "upload_failure_match_audible_magic" or "matches an existing recording" in error_message:
        return (
            f"Suno 拒绝第 {seg.index}/{total} 段：音频匹配到它的版权/已有录音库。"
            "这不是登录或程序上传错误。请换成你自己有权使用的原创音频、AI 生成音频或未被 Suno 指纹库拦截的素材再测试。"
        )
    return f"Suno 拒绝第 {seg.index}/{total} 段：{status_payload}"


def upload_segment(client: SunoClient, seg: Segment, total: int, submit_gate: Optional["AdaptiveSubmitGate"] = None) -> Dict[str, Any]:
    client.metric_inc("segmentUploadAttempts")
    log(f"[上传 {seg.index}/{total}] 准备上传片段：{seg.fileName}，时长 {seg.duration:.2f} 秒")
    # ── 提交阶段（init+S3+finish）：只这一段受 submit_gate 的 2 lane 限流；提交完【立即释放】，
    #    后面「等 Suno 处理」的轮询不再占名额 → 轮询用满 workers 路并发（对齐3.1双池，修 18 分钟慢的根因）──
    if submit_gate is not None:
        submit_gate.acquire()
    try:
        init = retry_call(
            f"上传初始化 {seg.index}/{total}",
            lambda: client.api("POST", "/api/uploads/audio/", {"extension": "wav", "upload_type": "studio_file_upload"}, timeout=60),
        )
        mime = mimetypes.guess_type(seg.fileName)[0] or "audio/wav"
        # multipart_post 内部已对 S3 网络/5xx 做 8 次重试。这里不再套 retry_call：
        # 预签名地址过期返回 403 时，必须退回整段上传重新 init，反复刷旧 URL 永远不会成功。
        status = multipart_post(
            init["url"], init.get("fields") or {}, seg.path, seg.fileName, mime
        )
        if status not in (200, 201, 204):
            raise RuntimeError(f"上传到临时存储失败，状态码：{status}")
        retry_call(
            f"确认上传完成 {seg.index}/{total}",
            lambda: client.api("POST", f"/api/uploads/audio/{init['id']}/upload-finish/", {"upload_type": "studio_file_upload", "upload_filename": seg.fileName}, timeout=90),
        )
    except Exception:
        if submit_gate is not None:
            submit_gate.on_submit_error()
            submit_gate.release()
        raise
    if submit_gate is not None:
        submit_gate.on_submit_success()
        submit_gate.release()   # 提交完成即释放提交名额，轮询阶段不再占用
    st = {}
    # 对齐 Win 3.1：提交完立即进入错峰轮询，不再每片固定空等 5 秒。
    for poll in range(150):
        _PROCESS_POLL_GATE.wait_turn(seg.index)  # [对齐3.1] 轮询错峰：多段状态查询错开~200ms，别齐发撞429
        try:
            st = retry_call(
                f"查询上传状态 {seg.index}/{total}",
                lambda: client.api("GET", f"/api/uploads/audio/{init['id']}/", timeout=60),
            )
        except Exception as exc:
            if is_processing_not_ready_error(exc):
                if poll % 5 == 0:
                    log(f"[上传 {seg.index}/{total}] Suno 状态暂未可见（404），继续轮询")
                time.sleep((_UPLOAD_THROTTLE.process_poll_ms / 1000.0) if _UPLOAD_THROTTLE else 1.2)
                continue
            raise
        upload_status = str(st.get("status") or "")
        if upload_status == "complete" and st.get("s3_id"):
            break
        if any(x in upload_status.lower() for x in ["failed", "error", "blocked", "rejected"]):
            raise UploadRejectedError(upload_failure_message(st, seg, total), st, policy_block=is_policy_block_payload(st))
        if poll % 5 == 0:
            log(f"[上传 {seg.index}/{total}] 等待 Suno 处理片段，当前状态：{status_text(upload_status)}")
        # [3.1] 轮询间隔跟随 throttle：未限流 1.2s；撞过 429 则拉长（+1000ms，最多10s），减压
        time.sleep((_UPLOAD_THROTTLE.process_poll_ms / 1000.0) if _UPLOAD_THROTTLE else 1.2)
    clip_id = None
    try:
        clip = retry_call(
            f"初始化片段素材 {seg.index}/{total}",
            lambda: client.api("POST", f"/api/uploads/audio/{init['id']}/initialize-clip/", {}, timeout=90),
        )
        clip_id = clip.get("clip_id") or st.get("s3_id")
        if clip_id:
            try:
                client.api("POST", f"/api/gen/{clip_id}/set_metadata/", {"title": seg.fileName, "is_audio_upload_tos_accepted": True}, timeout=60)
            except Exception as exc:
                log(f"[上传 {seg.index}/{total}] 设置片段标题失败，已忽略：{exc}")
    except Exception as exc:
        log(f"[上传 {seg.index}/{total}] 初始化片段素材失败，继续尝试拼接：{exc}")
    row = {
        "index": seg.index,
        "fileName": seg.fileName,
        "clipId": clip_id,
        "uploadId": init["id"],
        "duration": seg.duration,
        "srcStartSec": seg.srcStartSec,
        "srcEndSec": seg.srcEndSec,
        "timelineStartSec": seg.timelineStartSec,
        "timelineEndSec": seg.timelineEndSec,
        "fadeInSec": seg.fadeInSec,
        "fadeOutSec": seg.fadeOutSec,
        "recoveryDepth": seg.recoveryDepth,
        "parentFileName": seg.parentFileName,
        "s3Id": st.get("s3_id"),
    }
    try:
        remember_uploaded_clip(row)
    except Exception as exc:
        # 清理索引只是售后能力，写盘失败绝不能把已经上传成功的素材改判失败，
        # 更不能触发整段重复上传。
        log(f"[清理索引] 保存线上记录识别凭据失败，已忽略：{exc}")
    log(f"[上传 {seg.index}/{total}] 片段上传完成，uploadId={row['uploadId']} clipId={row.get('clipId')}")
    client.metric_inc("segmentSuccess")
    return row


def try_upload_once(client: SunoClient, seg: Segment, total: int, attempts: int = 1, submit_gate: Optional["AdaptiveSubmitGate"] = None) -> Dict[str, Any]:
    """尝试上传一个片段：成功返回 row，失败抛异常。attempts 为同段就地重试次数（每次间隔等待）。"""
    last_exc: Optional[Exception] = None
    attempts = max(1, int(attempts))
    for attempt in range(1, attempts + 1):
        try:
            if attempt > 1:
                log(f"[上传] 重试：{seg.fileName}，第 {attempt}/{attempts} 次")
            row = upload_segment(client, seg, total, submit_gate=submit_gate)
            if seg.parentFileName:
                row["recoveredFrom"] = seg.parentFileName
            return row
        except Exception as exc:
            last_exc = exc
            if is_auth_error(exc):
                raise  # 登录失效：重试无意义，直接上抛终止整单
            if attempt < attempts:
                wait = min(30, attempt * (12 if is_transient_error(exc) else 3))  # 429/限流等更久
                log(f"[上传] 暂时失败：{seg.fileName}；原因：{exc}；等待 {wait} 秒后重试")
                time.sleep(wait)
                continue
    raise last_exc if last_exc else RuntimeError(f"上传失败: {seg.fileName}")


def split_segment_three(seg: Segment, out_dir: pathlib.Path) -> List[Segment]:
    """把一个片段三等分；子段带原始时间轴子位置，拼接时自动归位到原顺序。"""
    retry_dir = out_dir / "retry_segments"
    retry_dir.mkdir(parents=True, exist_ok=True)
    with wave.open(str(seg.path), "rb") as wf:
        channels = wf.getnchannels()
        sample_width = wf.getsampwidth()
        rate = wf.getframerate()
        total_frames = wf.getnframes()
        pcm = wf.readframes(total_frames)
    bytes_per_frame = channels * sample_width
    b1 = max(1, total_frames // 3)
    b2 = max(b1 + 1, (2 * total_frames) // 3)
    frame_ranges = [(0, b1, "a"), (b1, b2, "b"), (b2, total_frames, "c")]
    stem = safe_audio_stem(seg.fileName)
    children: List[Segment] = []
    for (start_frame, end_frame, suffix) in frame_ranges:
        raw = pcm[start_frame * bytes_per_frame : end_frame * bytes_per_frame]
        start_off = start_frame / float(rate)
        end_off = end_frame / float(rate)
        duration = max(0.01, end_off - start_off)
        name = f"{stem}_d{seg.recoveryDepth + 1}{suffix}.wav"
        path = retry_dir / name
        with wave.open(str(path), "wb") as out:
            out.setnchannels(channels)
            out.setsampwidth(sample_width)
            out.setframerate(rate)
            out.writeframes(raw)
        children.append(
            Segment(
                index=seg.index,
                path=path,
                fileName=name,
                srcStartSec=seg.srcStartSec + start_off,
                srcEndSec=seg.srcStartSec + end_off,
                timelineStartSec=seg.timelineStartSec + start_off,
                timelineEndSec=seg.timelineStartSec + end_off,
                duration=duration,
                fadeInSec=0.0,
                fadeOutSec=0.0,
                recoveryDepth=seg.recoveryDepth + 1,
                parentFileName=seg.parentFileName or seg.fileName,
            )
        )
    log(
        f"[恢复] 三等分重传：{seg.fileName} -> "
        f"{children[0].fileName} / {children[1].fileName} / {children[2].fileName}"
        f"（各 {children[0].duration:.2f}/{children[1].duration:.2f}/{children[2].duration:.2f} 秒）"
    )
    return children


def split_segment_two(seg: Segment, out_dir: pathlib.Path) -> List[Segment]:
    """把一个片段对半切（中点下刀）。专用于【歌词版权】补救：在段中间切一刀，
    通常正好把段内那句被识别的整词切断，两半各自就不含完整一句了。
    子段带原始时间轴子位置，拼接时自动归位。"""
    retry_dir = out_dir / "retry_segments"
    retry_dir.mkdir(parents=True, exist_ok=True)
    with wave.open(str(seg.path), "rb") as wf:
        channels = wf.getnchannels()
        sample_width = wf.getsampwidth()
        rate = wf.getframerate()
        total_frames = wf.getnframes()
        pcm = wf.readframes(total_frames)
    bytes_per_frame = channels * sample_width
    mid = max(1, total_frames // 2)
    stem = safe_audio_stem(seg.fileName)
    children: List[Segment] = []
    for (start_frame, end_frame, suffix) in [(0, mid, "L"), (mid, total_frames, "R")]:
        raw = pcm[start_frame * bytes_per_frame : end_frame * bytes_per_frame]
        start_off = start_frame / float(rate)
        end_off = end_frame / float(rate)
        duration = max(0.01, end_off - start_off)
        name = f"{stem}_h{seg.recoveryDepth + 1}{suffix}.wav"
        path = retry_dir / name
        with wave.open(str(path), "wb") as out:
            out.setnchannels(channels)
            out.setsampwidth(sample_width)
            out.setframerate(rate)
            out.writeframes(raw)
        children.append(
            Segment(
                index=seg.index,
                path=path,
                fileName=name,
                srcStartSec=seg.srcStartSec + start_off,
                srcEndSec=seg.srcStartSec + end_off,
                timelineStartSec=seg.timelineStartSec + start_off,
                timelineEndSec=seg.timelineStartSec + end_off,
                duration=duration,
                fadeInSec=0.0,
                fadeOutSec=0.0,
                recoveryDepth=seg.recoveryDepth + 1,
                parentFileName=seg.parentFileName or seg.fileName,
            )
        )
    log(
        f"[歌词补救] 对半切断歌词：{seg.fileName} -> "
        f"{children[0].fileName} / {children[1].fileName}"
        f"（各 {children[0].duration:.2f}/{children[1].duration:.2f} 秒）"
    )
    return children


def split_failed_segment(seg: Segment, out_dir: pathlib.Path, overlap_sec: float = 0.08) -> List[Segment]:
    """[移植自2.3.2] split_failed_segment：被 Suno 处理返回 failed/rejected/blocked/error（版权/内容
    识别拦截）的片段，不放弃——在中段 35%-65% 用 RMS 找静点【对半切成两个子段】，带 overlap、
    继承父段 fade，重新入队上传。逻辑：Suno 版权指纹需要足够连续时长，切碎+overlap 破坏指纹连续性
    即可绕过，crossfade（子段 fade = 2×overlap）保证拼回无缝。递归深度由外层 max_depth 控制。
    比我们原来的 split_segment_two（纯中点、无静点、无 overlap、无 fade 继承）更强。
    需要 numpy；缺失时由调用方回退到 split_segment_two。"""
    arr, rate, ch = _read_wav_np(seg.path)
    dur = len(arr) / rate
    if dur <= 0.35:
        raise RuntimeError(f"cannot split very short failed segment: {seg.fileName} {dur:.3f}s")

    rms, step_sec = _local_rms_envelope(arr, rate)
    lo = max(0, int((dur * 0.35) / step_sec))
    hi = min(len(rms) - 1, int((dur * 0.65) / step_sec))
    if hi > lo:
        window = rms[lo:hi + 1]
        # 在中段 35%-65% 里，取 percentile-50 以下最接近中点的静点下刀。
        quiet_limit = float(np.percentile(window, 50))
        candidates = np.flatnonzero(window <= quiet_limit)
        midpoint = int((dur / 2.0) / step_sec) - lo
        best = min((int(x) for x in candidates), key=lambda x: abs(x - midpoint))
        cut = (lo + best) * step_sec
    else:
        cut = dur / 2.0
    ov = min(float(overlap_sec), max(0.0, dur / 8.0))

    retry_dir = out_dir / "retry_segments"
    retry_dir.mkdir(parents=True, exist_ok=True)
    stem = safe_audio_stem(seg.fileName)
    depth = seg.recoveryDepth + 1
    # 两个子段：a=[0, cut+ov] 继承父段 fadeIn、fadeOut=2ov；b=[cut-ov, dur] fadeIn=2ov、继承父段 fadeOut。
    specs = [
        ("a", 0.0, round(min(dur, cut + ov), 3), seg.fadeInSec, round(ov * 2, 3)),
        ("b", round(max(0.0, cut - ov), 3), round(dur, 3), round(ov * 2, 3), seg.fadeOutSec),
    ]
    children: List[Segment] = []
    for suffix, rel_start, rel_end, fade_in, fade_out in specs:
        a = int(round(rel_start * rate))
        b = int(round(rel_end * rate))
        name = f"{stem}_rs{depth}{suffix}.wav"
        path = retry_dir / name
        _write_wav_np(path, arr[a:b], rate, ch)
        duration = max(0.01, rel_end - rel_start)
        children.append(
            Segment(
                index=seg.index,
                path=path,
                fileName=name,
                srcStartSec=seg.srcStartSec + rel_start,
                srcEndSec=seg.srcStartSec + rel_end,
                timelineStartSec=seg.timelineStartSec + rel_start,
                timelineEndSec=seg.timelineStartSec + rel_end,
                duration=duration,
                fadeInSec=fade_in,
                fadeOutSec=fade_out,
                recoveryDepth=depth,
                parentFileName=seg.parentFileName or seg.fileName,
            )
        )
    log(
        f"[恢复] 切碎绕版权重切：{seg.fileName} {dur:.2f}s -> "
        f"{children[0].fileName} {children[0].duration:.2f}s + "
        f"{children[1].fileName} {children[1].duration:.2f}s"
        f"（切点 {cut:.2f}s、overlap {ov:.3f}s、静点二分）"
    )
    return children


def split_failed_segment_chunks(
    seg: Segment,
    out_dir: pathlib.Path,
    chunk_sec: float = 2.5,
    overlap_sec: float = 0.08,
    min_chunk_sec: float = 1.8,
) -> List[Segment]:
    """对齐 Win 3.1：版权/拦截失败后一次切成约 2.5 秒原速小段。"""
    arr, rate, ch = _read_wav_np(seg.path)
    dur = len(arr) / rate
    if dur <= min_chunk_sec:
        raise RuntimeError(f"segment already at minimum chunk size: {seg.fileName} {dur:.3f}s")

    chunk_sec = max(min_chunk_sec, min(float(chunk_sec), dur))
    ov = max(0.0, min(float(overlap_sec), chunk_sec * 0.25))
    spans: List[tuple[float, float]] = []
    pos = 0.0
    while pos < dur - 0.05:
        core_end = min(dur, pos + chunk_sec)
        if 0 < dur - core_end < min_chunk_sec * 0.6:
            core_end = dur
        rel_start = max(0.0, pos - (ov if spans else 0.0))
        rel_end = min(dur, core_end + (ov if core_end < dur - 0.001 else 0.0))
        spans.append((rel_start, rel_end))
        pos = core_end
        if core_end >= dur - 0.001:
            break
    if len(spans) < 2:
        raise RuntimeError(
            f"cannot chunk-split {seg.fileName} {dur:.2f}s into >=2 parts "
            f"(chunk={chunk_sec:.2f}s)"
        )

    retry_dir = out_dir / "retry_segments"
    retry_dir.mkdir(parents=True, exist_ok=True)
    stem = safe_audio_stem(seg.fileName)
    depth = seg.recoveryDepth + 1
    children: List[Segment] = []
    for index, (rel_start, rel_end) in enumerate(spans):
        a = int(round(rel_start * rate))
        b = int(round(rel_end * rate))
        name = f"{stem}_rc{depth}_{index + 1}_{rel_start:.2f}-{rel_end:.2f}s.wav"
        path = retry_dir / name
        _write_wav_np(path, arr[a:b], rate, ch)
        children.append(
            Segment(
                index=seg.index,
                path=path,
                fileName=name,
                srcStartSec=seg.srcStartSec + rel_start,
                srcEndSec=seg.srcStartSec + rel_end,
                timelineStartSec=seg.timelineStartSec + rel_start,
                timelineEndSec=seg.timelineStartSec + rel_end,
                duration=max(0.01, rel_end - rel_start),
                fadeInSec=seg.fadeInSec if index == 0 else 2 * ov,
                fadeOutSec=seg.fadeOutSec if index == len(spans) - 1 else 2 * ov,
                recoveryDepth=depth,
                parentFileName=seg.parentFileName or seg.fileName,
            )
        )
    log(
        f"[版权补救] 3.1定长切碎：{seg.fileName} {dur:.2f}s -> "
        f"{len(children)} 段（目标 {chunk_sec:.2f}s、overlap {ov:.3f}s）"
    )
    return children


def upload_all_with_recovery(
    client: SunoClient,
    segments: List[Segment],
    total: int,
    out_dir: pathlib.Path,
    emit_row,
    retry_attempts: int = 2,
    three_split_max_depth: int = 2,
    min_part_sec: float = 0.6,
    concurrency: int = 5,
    retry_split_min_sec: float = 0.4,
    retry_split_max_depth: int = 6,
    retry_overlap_sec: float = 0.08,
    retry_chunk_sec: float = 2.5,
    resume_rows: Optional[List[Dict[str, Any]]] = None,
) -> List[Segment]:
    """
    并发上传策略（多线程；瓶颈是逐段等 Suno 处理的轮询，I/O 密集，线程并发最划算）：
      并发上传所有段；版权/曲库拒绝【第一次确认后立即按 Win 3.1 切成约2.5秒小段】，不再把
      同一个必失败父段完整上传4遍。网络/5xx/429 才使用外层 retry_attempts。
      各段按原始时间轴位置归位，顺序不受上传/完成次序影响。
      登录失效（401）立即终止整单（再传也全废）。
    [移植自2.3.2] 音频指纹版权拦截（policy_block）现在也会切碎绕版权重切，不再直接跳过。
    返回最终仍无法上传（太短/超深）被放弃的段列表。
    """
    _guard("check_upload")  # 上传入口多点校验（软模式失败不拦）
    workers = max(1, int(concurrency))
    global _UPLOAD_THROTTLE
    _UPLOAD_THROTTLE = UploadThrottle(workers)   # [3.1] 撞429自适应降总并发+拉长轮询、连续成功恢复
    emit_lock = threading.Lock()
    collect_lock = threading.Lock()
    skipped: List[Segment] = []

    # [移植自2.3.2] 断点续传：读回已落盘的上传进度，时间线区间已被连续覆盖的段整段跳过、只补没传的。
    covered_rows = list(resume_rows or [])
    if covered_rows:
        pending: List[Segment] = []
        resumed = 0
        for seg in segments:
            if rows_cover_segment(covered_rows, seg):
                resumed += 1
                log(f"[续传] 跳过已上传段 {seg.index}/{total}：{seg.fileName}（时间线 {seg.timelineStartSec:.1f}-{seg.timelineEndSec:.1f}s 已覆盖）")
                continue
            pending.append(seg)
        if resumed:
            log(f"[续传] 复用上次进度：{resumed}/{len(segments)} 段已传完直接跳过，本次只补 {len(pending)} 段")
        segments = pending
        if not segments:
            log("[续传] 全部段此前已上传完成，直接进入拼接/渲染")
            return skipped
    auth_exc: List[Exception] = []
    transient_fatal_exc: List[Exception] = []
    task_stop = threading.Event()  # 401/持续网络故障熔断：停止派发新段，保留已落盘进度续传。

    # 同一首商业歌可能让大部分 5.4s 父段命中 Audible Magic。旧流程是每段都先
    # 完整上传一次、确认必败后才切 2.5s，白白消耗一组 init/finish/轮询配额。
    # 但真实《红尘客栈》也出现了「有些父段直接通过、有些被拦」的混合情况：过早全曲切小反而
    # 会把原本 1 次能过的段变成 2 次。直接切小的请求数约为2；先试父段再补救为1+2p，
    # 因此拦截率 p>50% 时直接切小更省。这里从全曲不同位置采样，8 个样本中至少5个被拦
    # （>=60%）才启用，既减少误判，又能尽早省掉后续必失败的父段请求。
    policy_probe_lock = threading.Lock()
    policy_parent_samples = 0
    policy_parent_blocks = 0
    policy_bypass_mode = threading.Event()

    def note_parent_policy_result(seg: Segment, blocked: bool) -> None:
        nonlocal policy_parent_samples, policy_parent_blocks
        if int(seg.recoveryDepth) != 0:
            return
        with policy_probe_lock:
            policy_parent_samples += 1
            if blocked:
                policy_parent_blocks += 1
            client.metric_inc("policyProbeParents")
            if blocked:
                client.metric_inc("policyProbeBlocks")
            block_rate = policy_parent_blocks / max(1, policy_parent_samples)
            if (
                policy_parent_samples >= 8
                and policy_parent_blocks >= 5
                and block_rate >= 0.60
                and not policy_bypass_mode.is_set()
            ):
                policy_bypass_mode.set()
                log(
                    f"[版权加速] 原始片段指纹拦截率 {policy_parent_blocks}/{policy_parent_samples}="
                    f"{block_rate:.0%}；"
                    "后续父段将直接按 2.5 秒切小，不再浪费一次必失败上传"
                )

    def safe_emit(row: Dict[str, Any]) -> None:
        with emit_lock:
            emit_row(row)

    # [移植自2.3.2] 自适应并发爬坡：提交阶段并发从 2 起步、连续成功爬到 4→6、报错降回 3。
    submit_gate = AdaptiveSubmitGate(min(2, workers))   # [对齐3.1] 提交固定 2 lane，处理/轮询池仍 workers 路

    # [对齐3.1·根治慢] 切碎绕版权重传的子段【回队列并发消费】，而非同线程递归 work(child)。
    # 你们几乎每段都撞版权切碎——旧的同线程递归把每段整棵切碎子树串行化（并发退化成 ~1 路），
    # 这是"传版权音乐十几分钟 vs 3.1 几分钟"的根因。改成回队列后，子段进池满 workers 路并发。
    # 先把均匀分布在全曲的 8 个父段放到队首做版权探针，不能只看歌曲开头。
    # 上传结果最终仍按 timeline 排序，探针顺序不会改变成品音频。
    probe_count = min(8, len(segments))
    probe_indexes = {
        round(i * (len(segments) - 1) / max(1, probe_count - 1))
        for i in range(probe_count)
    }
    probe_segments = [seg for i, seg in enumerate(segments) if i in probe_indexes]
    remaining_segments = [seg for i, seg in enumerate(segments) if i not in probe_indexes]
    work_queue: List[Segment] = probe_segments + remaining_segments
    work_queue_lock = threading.Lock()

    def _enqueue(segs: List[Segment]) -> None:
        with work_queue_lock:
            work_queue.extend(segs)

    def _enqueue_front(segs: List[Segment]) -> None:
        """对齐 Win 3.1 push_retry：补救子段优先于后续必然撞版权的父段。"""
        with work_queue_lock:
            work_queue[0:0] = list(segs)

    def _dequeue() -> Optional[Segment]:
        with work_queue_lock:
            return work_queue.pop(0) if work_queue else None

    def gated_first_upload(seg: Segment) -> Dict[str, Any]:
        """首次上传：submit_gate 只在 upload_segment 的【提交阶段】生效（对齐3.1双池），
        轮询「等 Suno 处理」不再占提交名额，处理阶段用满 workers 路并发。"""
        # 版权失败必须先返回分类，再决定切碎；这里不做同片段无差别4连刷。
        return try_upload_once(client, seg, total, attempts=1, submit_gate=submit_gate)

    def flag_auth(exc: Exception) -> None:
        # 账号安全：登录失效后绝不能继续往失效/可能被风控的 token 上猛灌请求（那是给 Suno 的滥用信号）。
        with collect_lock:
            auth_exc.append(exc)
        task_stop.set()

    def flag_transient_fatal(seg: Segment, exc: Exception) -> None:
        """网络/S3 重试耗尽时终止本轮，不得把它伪装成片段被 Suno 永久拒绝。"""
        with collect_lock:
            if not transient_fatal_exc:
                transient_fatal_exc.append(exc)
                log(
                    f"[网络暂停] {seg.fileName} 经多次重试仍失败，停止本轮并保留已上传进度：{exc}"
                )
        task_stop.set()

    def can_retry_split(seg: Segment) -> bool:
        # [移植自2.3.2] can_retry_split_error：切到约 retry_split_min_sec（0.4s）或超深就停手放弃。
        return bool(
            seg.duration > max(0.35, float(retry_split_min_sec) * 2.0)
            and int(seg.recoveryDepth) < int(retry_split_max_depth)
        )

    def can_retry_chunk_split(seg: Segment) -> bool:
        return bool(
            float(retry_chunk_sec) > 0
            and seg.duration > max(float(retry_split_min_sec), float(retry_chunk_sec) * 0.95)
            and int(seg.recoveryDepth) < int(retry_split_max_depth)
        )

    def recut_and_requeue(
        seg: Segment,
        reason: str,
        min_piece_sec: Optional[float] = None,
    ) -> bool:
        """[移植自2.3.2] 切碎绕版权重切：静点二分成两子段（带 overlap+继承 fade）重新入队上传。
        numpy 不可用时回退到原 split_segment_two（纯中点对半）。返回是否已处理（True=已重排队）。"""
        can_split = can_retry_split(seg) if min_piece_sec is None else bool(
            seg.duration > max(0.35, float(min_piece_sec) * 2.0)
            and int(seg.recoveryDepth) < int(retry_split_max_depth)
        )
        if not can_split:
            return False
        try:
            if np is not None:
                children = split_failed_segment(seg, out_dir, overlap_sec=retry_overlap_sec)
            else:
                children = split_segment_two(seg, out_dir)
        except Exception as sx:
            log(f"[跳过] {reason}切碎重切失败，放弃：{seg.fileName}；{sx}")
            with collect_lock:
                skipped.append(seg)
            return True
        if not task_stop.is_set():
            _enqueue(children)   # [对齐3.1] 子段回队列，由主循环并发派发到池（不再同线程串行递归）
        return True

    def chunk_recut_and_requeue(seg: Segment, reason: str) -> bool:
        """版权/曲库命中专用：按 3.1 定长策略一次切小后回队列。"""
        if not can_retry_chunk_split(seg):
            return False
        try:
            children = split_failed_segment_chunks(
                seg,
                out_dir,
                chunk_sec=retry_chunk_sec,
                overlap_sec=retry_overlap_sec,
                min_chunk_sec=retry_split_min_sec,
            )
        except Exception as sx:
            log(f"[跳过] {reason}定长切碎失败，放弃：{seg.fileName}；{sx}")
            with collect_lock:
                skipped.append(seg)
            return True
        client.metric_inc("policyRecuts")
        if not task_stop.is_set():
            _enqueue_front(children)
        return True

    def work(seg: Segment) -> None:
        if task_stop.is_set():
            return  # 已检测到 401/持续网络故障：不再发起任何新上传
        try:
            if (
                policy_bypass_mode.is_set()
                and int(seg.recoveryDepth) == 0
                and can_retry_chunk_split(seg)
            ):
                client.metric_inc("policyBypassParents")
                log(f"[版权加速] 跳过必失败父段，直接切小：{seg.fileName}")
                if chunk_recut_and_requeue(seg, "版权加速"):
                    return
            try:
                row = gated_first_upload(seg)
                safe_emit(row)
                note_parent_policy_result(seg, blocked=False)
                if _UPLOAD_THROTTLE is not None:
                    _UPLOAD_THROTTLE.on_success()   # [3.1] 一段成功 → 连续成功计数，够3段则恢复并发/轮询
                return
            except Exception as exc:
                if is_auth_error(exc):
                    flag_auth(exc)
                    return
                if is_lyrics_copyright_error(exc):
                    # 歌词版权（与音频指纹不同的另一道关）：重试若干次仍被拦，说明这段含一句被持续
                    # 识别的整词。自动补救：[移植自2.3.2] 静点二分切一刀把整句切断（带 overlap+继承 fade），
                    # 两半各自再传（各自又会重试、吃掉检测的随机性）；递归到切分下限。
                    if seg.duration >= 2 * MIN_LYRIC_PIECE_SEC:
                        if recut_and_requeue(seg, "歌词补救", MIN_LYRIC_PIECE_SEC):
                            return
                    # 已切到下限仍被歌词拦：再硬刷几次（靠检测随机性），真不行才跳过。attempts 小一点省时间。
                    log(f"[歌词补救] {seg.fileName} 已达切分下限（{seg.duration:.2f}s），加重试硬刷：{exc}")
                    try:
                        safe_emit(try_upload_once(client, seg, total, attempts=3, submit_gate=submit_gate))
                        return
                    except Exception as exc2:
                        if is_auth_error(exc2):
                            flag_auth(exc2)
                            return
                        if is_transient_error(exc2):
                            flag_transient_fatal(seg, exc2)
                            return
                        log(f"[跳过] 歌词版权始终未过，跳过：{seg.fileName}；{exc2}")
                        with collect_lock:
                            skipped.append(seg)
                        return
                if is_policy_block_error(exc):
                    # [移植自2.3.2] 音频指纹版权拦截（audible_magic/matches existing recording）：不再直接跳过。
                    # 第一次确认版权/曲库命中就按 Win 3.1 定长切碎，不再原片重复4次后才处理。
                    log(f"[版权补救] {seg.fileName} 撞音频指纹拦截，立即按3.1定长切碎：{exc}")
                    note_parent_policy_result(seg, blocked=True)
                    if chunk_recut_and_requeue(seg, "版权补救"):
                        return
                    log(f"[跳过] 已达切分下限仍被音频指纹拦，放弃：{seg.fileName}；{exc}")
                    with collect_lock:
                        skipped.append(seg)
                    return
                if is_transient_error(exc):
                    # 429/网络抖动是【纯瞬时】的（实测：慢发 0 限流、爆发才有、秒恢复）。
                    # 绝不因限流丢段——多次退避重试 + 全局限速器自动降速，限流总会让出来。
                    log(f"[限流] {seg.fileName} 撞瞬时限流，退避重试到过（不丢段）：{exc}")
                    client.metric_inc("transientOuterRetries")
                    try:
                        safe_emit(try_upload_once(
                            client,
                            seg,
                            total,
                            attempts=max(1, int(retry_attempts)),
                            submit_gate=submit_gate,
                        ))
                        return
                    except Exception as exc2:
                        if is_auth_error(exc2):
                            flag_auth(exc2)
                            return
                        if is_transient_error(exc2):
                            flag_transient_fatal(seg, exc2)
                            return
                        exc = exc2
                log(f"[跳过] 重试仍失败，跳过此段（不切分；Suno 最短 6s）：{seg.fileName}；原因：{exc}")
                with collect_lock:
                    skipped.append(seg)
        except Exception as unexpected:
            # 兜底：任何未分类的意外异常（磁盘满 / wave 读写错等）也归入跳过，
            # 保证整单不会因单段崩掉、已成功的段不丢（异常下也尽力守住"零空白"承诺）。
            if is_transient_error(unexpected):
                flag_transient_fatal(seg, unexpected)
                return
            log(f"[跳过] 片段处理意外异常，跳过：{seg.fileName}；{unexpected!r}")
            with collect_lock:
                skipped.append(seg)

    log(
        f"[上传] 并发上传启动：处理/轮询池={workers} 路，提交固定 {submit_gate.limit} lane（对齐3.1），共 {len(segments)} 段"
        f"（版权命中→首次失败立即按2.5秒定长切碎；401 主动刷新登录态）"
    )
    try:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            inflight = set()
            while True:
                # [3.1核心] 总在途上限 lane_cap = min(workers, throttle动态并发)；只有处理桶429才降到4。
                lane_cap = max(1, min(workers, _UPLOAD_THROTTLE.max_concurrency)) if _UPLOAD_THROTTLE else workers
                while len(inflight) < lane_cap and not task_stop.is_set():
                    seg = _dequeue()
                    if seg is None:
                        break
                    inflight.add(ex.submit(work, seg))
                if not inflight:
                    break   # 队列已空且无在途（或已 401 熔断）→ 全部处理完
                done, still = cf_wait(inflight, return_when=FIRST_COMPLETED)
                inflight = set(still)
                for fut in done:
                    try:
                        fut.result()   # work 内部已兜底 skip，正常不抛异常
                    except Exception:
                        pass
    finally:
        _UPLOAD_THROTTLE = None   # 任务结束，清理全局 throttle
        log("[指标] " + json.dumps(client.metrics_snapshot(), ensure_ascii=False, sort_keys=True))
    if auth_exc:
        raise auth_exc[0]
    if transient_fatal_exc:
        raise RuntimeError(
            "网络或临时存储服务持续失败，本轮已安全停止；"
            "已成功进度已保留，使用同一源文件重试会自动续传。"
            f"原因：{transient_fatal_exc[0]}"
        ) from transient_fatal_exc[0]
    ok = len(segments) - len(skipped)
    if skipped:
        log(f"[上传] 完成：{ok}/{len(segments)} 段成功；{len(skipped)} 段被拒已跳过（成品对应时间段留空）：")
        for seg in sorted(skipped, key=lambda s: s.timelineStartSec):
            log(f"   ✗ {seg.fileName}（{seg.timelineStartSec:.1f}-{seg.timelineEndSec:.1f}s）")
    else:
        log(f"[上传] 全部 {len(segments)} 段上传成功")
    return skipped


# ── [2026-07-20 清理扫描升级] 风聆临时素材命名规则（历代全集）──
# 强证据（strong）：以下命名只有风聆引擎会生成（含 1.0.4 至今的历代切片规则、
# carrier 载体分片、切分兜底 slice/seg，以及恢复/重切衍生后缀），配合
# metadata.type==upload 即可确认是风聆产生的临时素材，允许进入清理清单。
# 人工确认（review）：命名可能与其他来源撞车（如整曲变速中间件、无时间区间的
# 旧式 part 名），只列出展示，自动清理绝不动；任何情况下都不仅凭"音频较短"下结论。
_CLIP_STRONG_BASE_PATTERNS = (
    ("carrier_shard", re.compile(r"^carrier_shard_\d+(?:_r\d+)?$", re.I)),
    ("slice", re.compile(r"^slice_\d+(?:_r\d+)?$", re.I)),
    ("seg", re.compile(r"^seg_\d+(?:_r\d+)?$", re.I)),
    ("part", re.compile(r"(?:^|_)part\d+_[\d.]+s-[\d.]+s$", re.I)),
    ("uploaded_part", re.compile(r"^uploaded_part\d+_.+$", re.I)),
)
# 恢复/重切衍生后缀：_d1a/_h2L/_rs1b/_rc1_2_5.00-10.00s，可能叠在任意强证据基名后面。
_CLIP_RECOVERY_SUFFIX_RE = re.compile(
    r"_(?:d\d+[abc]|h\d+[lr]|rs\d+[ab]|rc\d+_\d+_[\d.]+-[\d.]+s)$", re.I
)
_CLIP_REVIEW_PATTERNS = (
    ("preproc_speed", re.compile(r"_preproc_spd[\d.]+x$", re.I)),
    ("part_legacy", re.compile(r"(?:^|_)part\d+_.+$", re.I)),
)

# 只从已知历史上传产物里回收 clipId。不递归扫描运行目录的其它
# JSON，避免把最终歌曲、Studio 工程或未来新增数据误当成临时素材。
_LOCAL_RUN_EVIDENCE_FILES = (
    "fast_restore_manifest.json",
    "carrier_shards_upload_progress.json",
    "uploaded_rows.progress.json",
    "uploaded_rows.json",
    "carrier_upload_row.json",
)


def classify_upload_clip_name(title: str) -> Optional[Dict[str, str]]:
    """按历代命名规则分类一个上传素材标题。
    返回 {"evidence": "strong"|"review", "pattern": 规则名, "baseName": 去掉恢复后缀后的基名}；
    完全不匹配返回 None。strong = 只有风聆会生成的机器命名；review = 疑似但需人工确认。"""
    name = str(title or "").strip()
    if not name.lower().endswith(".wav"):
        return None
    stem = name[:-4]
    base = stem
    for _ in range(4):  # 恢复后缀理论上不套娃，留几层余量
        stripped = _CLIP_RECOVERY_SUFFIX_RE.sub("", base)
        if stripped == base:
            break
        base = stripped
    for pattern_name, pattern in _CLIP_STRONG_BASE_PATTERNS:
        if pattern.search(base):
            return {"evidence": "strong", "pattern": pattern_name, "baseName": base}
    for pattern_name, pattern in _CLIP_REVIEW_PATTERNS:
        if pattern.search(stem):
            return {"evidence": "review", "pattern": pattern_name, "baseName": stem}
    return None


def looks_like_uploaded_slice_clip(clip: Dict[str, Any]) -> bool:
    """兼容旧调用：判断 feed 里的 clip 是否是风聆上传切片（强证据）。"""
    if not isinstance(clip, dict):
        return False
    if clip.get("is_trashed"):
        return False
    metadata = clip.get("metadata") if isinstance(clip.get("metadata"), dict) else {}
    if metadata.get("type") != "upload":
        return False
    info = classify_upload_clip_name(str(clip.get("title") or ""))
    return bool(info and info.get("evidence") == "strong")


def collect_local_run_evidence(
    app_root: Optional[pathlib.Path] = None,
    *,
    strict_files: bool = False,
    strict_durable: bool = False,
) -> Dict[str, Any]:
    """收集本机跑过的上传任务证据（fast_restore manifest / carrier 进度文件 / 上传历史）。
    返回的 known* 是任何本机记录里出现过的线上素材 id（manifest 证据）；
    最终歌曲不会进入这些集合：这里仅收集历史上传临时素材的 clipId，
    删除前还会以服务端 ``metadata.type == upload`` 再次核验。"""
    root = pathlib.Path(app_root) if app_root else APP_ROOT
    run_dir = root / "derived" / "auto_recut_run"
    known_clip: set = set()
    known_upload: set = set()
    account_clip: set = set()
    current_account = cleanup_protocol.token_account(read_json(TOKEN_FILE, {}))
    run_evidence_rows: Dict[str, Dict[str, Any]] = {}

    def _harvest(
        obj: Any,
        ok_run: bool,
        inherited_file_name: str = "",
        capture_run_row: bool = True,
    ) -> None:
        if isinstance(obj, dict):
            file_name = str(
                obj.get("fileName") or obj.get("file_name") or inherited_file_name or ""
            ).strip()
            clip_id = str(obj.get("clipId") or obj.get("clip_id") or "").strip()
            upload_id = str(obj.get("uploadId") or obj.get("upload_id") or "").strip()
            if clip_id:
                known_clip.add(clip_id)
                if current_account and obj.get("accountKey") == current_account:
                    account_clip.add(clip_id)
                if capture_run_row and file_name:
                    run_evidence_rows[clip_id] = {
                        "clipId": clip_id,
                        "uploadId": upload_id,
                        "fileName": file_name,
                    }
            if upload_id:
                known_upload.add(upload_id)
            for value in obj.values():
                if isinstance(value, (dict, list)):
                    _harvest(value, ok_run, file_name, capture_run_row)
        elif isinstance(obj, list):
            for item in obj:
                _harvest(item, ok_run, inherited_file_name, capture_run_row)

    run_count = 0
    success_count = 0
    try:
        children = sorted(run_dir.iterdir()) if run_dir.exists() else []
    except OSError:
        children = []
    for child in children:
        if not child.is_dir():
            continue
        evidence_paths = [child / name for name in _LOCAL_RUN_EVIDENCE_FILES]
        existing_paths = [path for path in evidence_paths if path.is_file()]
        if not existing_paths:
            continue
        run_count += 1
        manifest_path = child / "fast_restore_manifest.json"
        manifest = read_json(manifest_path, {}) if manifest_path.exists() else {}
        ok_run = bool(
            (isinstance(manifest, dict) and str(manifest.get("stage") or "") == "done")
            or (child / "SUCCESS_SUMMARY.json").exists()
        )
        if ok_run:
            success_count += 1
        for evidence_path in existing_paths:
            if strict_files:
                # 清理前的回填属于删除闸门，不能复用 read_json() 的“首个合法
                # JSON 前缀”兼容逻辑。否则两段 JSON 被并发拼接、或合法 JSON
                # 后带垃圾时，尾部尚未固化的素材凭据会被静默丢弃，随后运行
                # 目录仍会被删除。这里必须要求整个文件从头到尾都是一个 JSON。
                try:
                    payload = json.loads(evidence_path.read_text(encoding="utf-8-sig"))
                except Exception as exc:
                    raise RuntimeError(
                        f"历史上传凭据无法读取：{evidence_path.name}"
                    ) from exc
                if not isinstance(payload, (dict, list)):
                    raise RuntimeError(
                        f"历史上传凭据无法读取：{evidence_path.name}"
                    )
            else:
                payload = read_json(evidence_path, None)
            if isinstance(payload, (dict, list)):
                _harvest(payload, ok_run)

    history = read_json(root / "upload_history.json", []) or []
    history_success = 0
    if isinstance(history, list):
        history_success = sum(
            1 for item in history if isinstance(item, dict) and item.get("status") == "success"
        )
    durable_path = root / "evidence/network/uploaded_clip_evidence.json"
    if strict_durable:
        with _CLEANUP_EVIDENCE_LOCK, _cleanup_evidence_file_lock(durable_path):
            durable_rows = _read_cleanup_evidence_strict(durable_path)
    else:
        durable = read_json(durable_path, {}) or {}
        durable_rows = durable.get("clips") if isinstance(durable, dict) else []
    durable_count = 0
    for item in durable_rows or []:
        if not isinstance(item, dict):
            continue
        before = len(known_clip)
        _harvest(item, bool(item.get("protected")), capture_run_row=False)
        if len(known_clip) > before:
            durable_count += 1
    return {
        "knownClipIds": known_clip,
        "knownUploadIds": known_upload,
        "accountClipIds": account_clip,
        # 兼容旧调用的字段保留为空。最终歌曲由服务端类型和命名双门保护，
        # 不能把成功任务的临时 upload clip 错当成最终歌曲永久保护。
        "protectedClipIds": set(),
        "protectedUploadIds": set(),
        "runCount": run_count,
        "successRunCount": success_count,
        "historySuccessCount": history_success,
        "durableEvidenceCount": durable_count,
        "runEvidenceRows": list(run_evidence_rows.values()),
    }


def backfill_uploaded_clip_evidence(app_root: Optional[pathlib.Path] = None) -> Dict[str, int]:
    """把旧运行目录中的最小素材识别凭据幂等合并到长期索引。

    只处理当前 app_root 和明确白名单文件；不遍历 editions 或其它正式
    系列的数据目录。写入失败会上抛，调用方可在删除运行目录前停下。
    """
    root = pathlib.Path(app_root) if app_root else APP_ROOT
    # 删除旧运行目录前走严格模式：白名单证据只要存在，就必须能完整
    # 解析；损坏/不可读时宁可保留临时目录，也不能静默丢失最后证据。
    collected = collect_local_run_evidence(root, strict_files=True)
    candidates = collected.get("runEvidenceRows") or []
    evidence_file = root / "evidence/network/uploaded_clip_evidence.json"
    with _CLEANUP_EVIDENCE_LOCK, _cleanup_evidence_file_lock(evidence_file):
        existing = _read_cleanup_evidence_strict(evidence_file)
        by_id: Dict[str, Dict[str, Any]] = {
            str(item.get("clipId") or "").strip(): dict(item)
            for item in existing
        }
        added = 0
        for item in candidates:
            if not isinstance(item, dict):
                continue
            clip_id = str(item.get("clipId") or "").strip()
            file_name = str(item.get("fileName") or "").strip()
            if not clip_id or not file_name:
                continue
            if clip_id in by_id:
                # 保留旧记录的时间，仅补齐旧格式可能缺失的安全字段。
                current = by_id.pop(clip_id)
                if not str(current.get("fileName") or "").strip():
                    current["fileName"] = file_name
                if not str(current.get("uploadId") or "").strip():
                    current["uploadId"] = str(item.get("uploadId") or "").strip()
                # 保持最近回填记录的顺序，但不再裁剪较早的证据。
                by_id[clip_id] = current
                continue
            by_id[clip_id] = {
                "clipId": clip_id,
                "uploadId": str(item.get("uploadId") or "").strip(),
                "fileName": file_name,
                "rememberedAt": int(time.time()),
            }
            added += 1
        if added or evidence_file.exists():
            _write_cleanup_evidence(evidence_file, list(by_id.values()))
        persisted = _trim_cleanup_evidence_rows(list(by_id.values()))
        return {"added": added, "total": len(persisted)}


_CLEANUP_DURATION_RULE = "duration-15-v1"


def _cleanup_duration(value):
    if isinstance(value, bool):
        return None
    try:
        seconds = float(value)
        return seconds if math.isfinite(seconds) and seconds > 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _cleanup_short_clip(clip):
    if not isinstance(clip, dict) or clip.get("is_trashed"):
        return False
    # Missing status is accepted for legacy complete records; explicit running
    # or unknown statuses are never treated as a finished short song.
    if clip.get("status") not in (None, "", "complete"):
        return False
    metadata = clip.get("metadata")
    seconds = _cleanup_duration(metadata.get("duration")) if isinstance(metadata, dict) else None
    return seconds is not None and seconds <= 15


def _cleanup_row_from_clip(clip: Dict[str, Any], info: Dict[str, str], source: str) -> Dict[str, Any]:
    metadata = clip.get("metadata") if isinstance(clip.get("metadata"), dict) else {}
    clip_id = str(clip.get("id") or "").strip()
    title = str(clip.get("title") or clip_id)
    # Do not round: 15.001 seconds must not become an eligible 15 seconds.
    duration_sec = _cleanup_duration(metadata.get("duration"))
    return {
        "clipId": clip_id,
        "fileName": title,
        "title": title,
        "source": source,
        "durationSec": duration_sec,
        "createdAt": str(clip.get("created_at") or "")[:19],
        "evidence": info.get("evidence"),
        "pattern": info.get("pattern"),
    }


_CLEANUP_GLOBAL_FAILURES = {401: "login_expired", 403: "access_denied", 429: "rate_limited"}


def _cleanup_http_status(exc: BaseException) -> int:
    seen = set()
    current = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, urllib.error.HTTPError):
            return current.code
        current = current.__cause__ or current.__context__
    match = re.match(r"^(?:GET|POST|PUT|DELETE|PATCH)\s+\S+\s+->\s+(\d{3})(?::|\s|$)", str(exc))
    return int(match.group(1)) if match else 0


def _cleanup_scan_abort_reason(exc: Exception) -> str:
    """识别整次扫描都无法继续的登录、权限或限流错误。

    清理模式的 SunoClient 在 api() 内分类并立即停止；不能再为每个
    历史素材重复请求。优先读取类型和异常链，不从响应正文猜状态码。
    """
    current: Optional[BaseException] = exc
    seen: set[int] = set()
    auth_error = False
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, cleanup_protocol.CleanupStopped):
            return current.cleanup_reason
        if isinstance(current, urllib.error.HTTPError):
            return _CLEANUP_GLOBAL_FAILURES.get(current.code, "")
        auth_error = auth_error or isinstance(current, UploadAuthError)
        current = current.__cause__ or current.__context__
    if auth_error:
        return "login_expired"
    # 兼容较老引擎没有保留 __cause__ 的固定包装格式。锚定在首行前缀，
    # 不能把素材标题、ID 或服务正文中的 401/403/429 当成全局失败。
    match = re.match(r"^(?:GET|POST|PUT|DELETE|PATCH)\s+\S+\s+->\s+(401|403|429)(?::|\s|$)", str(exc))
    return _CLEANUP_GLOBAL_FAILURES.get(int(match.group(1)), "") if match else ""


def scan_suno_library_slice_clips(client: SunoClient, max_pages: int = 50, *,
                                record_limit: Optional[int] = None,
                                inspected_ids: Optional[set] = None) -> tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """作品库 Feed 源：扫描临时素材，并正向证明是否已经扫到末页。

    请求成功不等于扫描完整。达到分页预算、接口失败或响应结构异常时，
    保留已经核验的候选，但明确返回部分结果，不把遗漏伪装成没有素材。
    """
    rows: List[Dict[str, Any]] = []
    seen = set()
    limit = 20
    pages_scanned = 0
    clips_inspected = 0
    clips_skipped_known = 0
    repositioned = False
    complete = False
    stop_reason = "page_limit"
    request_failures = 0
    invalid_responses = 0
    page_signatures = set()
    cursor = getattr(client, "cleanup_cursor", None)
    start_page, start_index = 0, 0
    cached_pages = {}
    if cursor and cursor.data["feedComplete"]:
        return [], {"pagesScanned": 0, "clipsInspected": 0, "feedScanComplete": True,
                    "feedStopReason": "complete", "feedRequestFailures": 0, "feedInvalidResponses": 0}
    # An offset alone skips songs after deletions. Locate the surviving anchor
    # near the hint; if it moved/disappeared, read from zero and skip known IDs.
    if cursor and cursor.anchor and cursor.data["offset"]:
        repositioned = True
        hint = max(0, (cursor.data["offset"] - 1) // limit - 1)
        try:
            for probe in range(hint, hint + 3):
                cleanup_protocol.checkpoint(client, "locating", 0, record_limit or 0)
                data = client.api("GET", f"/api/feed/v2?is_liked=false&limit={limit}&page={probe}", timeout=60)
                pages_scanned += 1
                clips = data.get("clips") if isinstance(data, dict) else None
                if not isinstance(clips, list) or len(clips) > limit:
                    raise cleanup_protocol.CleanupStopped("invalid_response")
                cached_pages[probe] = data
                anchors = [i for i, item in enumerate(clips) if isinstance(item, dict) and item.get("id") == cursor.anchor]
                if anchors:
                    start_page, start_index = probe, anchors[-1] + 1
                    repositioned = False
                    break
        except Exception as exc:
            return [], {"pagesScanned": pages_scanned, "clipsInspected": 0, "feedScanComplete": False,
                        "feedStopReason": _cleanup_scan_abort_reason(exc) or "request_failed",
                        "feedRequestFailures": 1, "feedInvalidResponses": 0}
    for page in range(start_page, start_page + max_pages):
        if record_limit is not None and clips_inspected >= record_limit:
            stop_reason = "batch_limit"
            break
        try:
            if repositioned and not clips_inspected:
                cleanup_protocol.checkpoint(client, "locating", clips_skipped_known, 0)
            else:
                cleanup_protocol.checkpoint(client, "scanning-library", clips_inspected, record_limit or 0)
            if page in cached_pages:
                data = cached_pages.pop(page)
            else:
                data = client.api("GET", f"/api/feed/v2?is_liked=false&limit={limit}&page={page}", timeout=60)
                pages_scanned += 1
        except Exception as exc:
            # 不将底层异常、目标地址或账号信息写入客户可复制的扫描结果。
            request_failures += 1
            stop_reason = _cleanup_scan_abort_reason(exc) or "request_failed"
            break
        clips = data.get("clips") if isinstance(data, dict) else None
        has_more = data.get("has_more") if isinstance(data, dict) else None
        if (
            not isinstance(clips, list)
            or (cursor is not None and len(clips) > limit)
            or (cursor is not None and any(not isinstance(c, dict)
                or not isinstance(c.get("id"), str) or not c["id"] or len(c["id"]) > 128 for c in clips))
            or (has_more is not None and not isinstance(has_more, bool))
            or (not clips and has_more is True)
        ):
            invalid_responses += 1
            stop_reason = "invalid_response"
            break
        # Keep the API page size fixed: changing it on the last page can change
        # offset-based pagination. If the server over-returns, inspect only the
        # remaining budget, including ordinary songs and review-only records.
        offset_in_page = start_index if page == start_page else 0
        inspected_page = clips[offset_in_page:] if cursor else (clips if record_limit is None else clips[:max(0, record_limit - clips_inspected)])
        signature = tuple(str(clip.get("id") or "") for clip in inspected_page if isinstance(clip, dict))
        if inspected_page and (not signature or not all(signature)
                or len(set(signature)) != len(signature) or signature in page_signatures):
            invalid_responses += 1
            stop_reason = "invalid_response"
            break
        page_signatures.add(signature)
        inspected_in_page = 0
        for index, clip in enumerate(inspected_page, offset_in_page):
            if record_limit is not None and clips_inspected >= record_limit:
                stop_reason = "batch_limit"
                break
            if cursor and len(cursor.pending) >= cleanup_protocol.BATCH_LIMIT:
                stop_reason = "candidate_limit"
                break
            try:
                control = getattr(client, "cleanup_control", None)
                if control is not None:
                    control.check()
            except cleanup_protocol.CleanupStopped as exc:
                stop_reason = exc.cleanup_reason
                break
            clip_id = str(clip.get("id") or "").strip() if isinstance(clip, dict) else ""
            inspected_in_page += 1
            if cursor and clip_id in cursor.seen:
                clips_skipped_known += 1
                cursor.position(clip_id, page * limit + index + 1)
                continue
            clips_inspected += 1
            if clip_id and inspected_ids is not None:
                inspected_ids.add(clip_id)
            if cursor and clip_id:
                cursor.inspect(clip_id, page * limit + index + 1)
            if not isinstance(clip, dict) or clip.get("is_trashed"):
                continue
            if not _cleanup_short_clip(clip):
                continue
            info = classify_upload_clip_name(str(clip.get("title") or "")) or {}
            if not clip_id or clip_id in seen:
                continue
            seen.add(clip_id)
            row = _cleanup_row_from_clip(clip, info, "suno-library")
            rows.append(row)
            if cursor:
                cursor.pending[clip_id] = dict(row)
        if cursor:
            cursor.save()
        if stop_reason in {"cancelled", "account_changed", "candidate_limit"}:
            break
        page_fully_inspected = offset_in_page + inspected_in_page == len(clips)
        if page_fully_inspected and (has_more is False or not clips or (has_more is None and len(clips) < limit)):
            complete = True
            stop_reason = "complete"
            if cursor:
                cursor.data["feedComplete"] = True
                cursor.save()
            break
        if record_limit is not None and clips_inspected >= record_limit:
            stop_reason = "batch_limit"
            break
    return rows, {
        "pagesScanned": pages_scanned,
        "clipsInspected": clips_inspected,
        "clipsSkippedKnown": clips_skipped_known,
        "feedRepositioned": repositioned,
        "feedScanComplete": complete,
        "feedStopReason": stop_reason,
        "feedRequestFailures": request_failures,
        "feedInvalidResponses": invalid_responses,
    }


# Workspace 反查间隔：Suno 没有 Workspace 列表接口，只能逐个核验，低速防 429。
_WORKSPACE_LOOKUP_INTERVAL = 0.6


def scan_workspace_evidence_clips(
    client: SunoClient,
    evidence: Dict[str, Any],
    skip_ids: Optional[set] = None,
    *, record_limit: Optional[int] = None, scan_offset: int = 0,
) -> tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Studio Workspace 源：用本机 manifest/进度文件里记录过的 clipId 逐个反查
    /api/clip/{id}，核验素材是否还在线上。这样旧版本遗留在 Workspace 的素材
    也能被发现（命名 + 本机 manifest 双重证据），已删除/已回收的自动跳过。"""
    rows: List[Dict[str, Any]] = []
    skip = set(skip_ids or set())
    cursor = getattr(client, "cleanup_cursor", None)
    if cursor:
        skip |= cursor.seen | cursor.history_seen
    candidates = sorted(set(evidence.get("knownClipIds") or set()) - skip)
    stats: Dict[str, Any] = {
        "lookupAttempted": 0, "lookupMissing": 0, "lookupFailed": 0,
        "lookupSkipped": 0, "workspaceScanComplete": True, "workspaceStopReason": "complete",
    }
    for clip_id in candidates:
        if cursor and len(cursor.pending) >= cleanup_protocol.BATCH_LIMIT:
            stats.update(workspaceScanComplete=False, workspaceStopReason="candidate_limit",
                         lookupSkipped=len(candidates) - stats["lookupAttempted"])
            break
        if record_limit is not None and stats["lookupAttempted"] >= record_limit:
            stats.update(workspaceScanComplete=False, workspaceStopReason="batch_limit",
                         lookupSkipped=len(candidates) - stats["lookupAttempted"])
            break
        try:
            cleanup_protocol.checkpoint(client, "scanning-history", scan_offset + stats["lookupAttempted"],
                                        scan_offset + (record_limit if record_limit is not None else len(candidates)))
            stats["lookupAttempted"] += 1
            clip = client.api("GET", f"/api/clip/{clip_id}", timeout=30)
        except Exception as exc:
            abort_reason = _cleanup_scan_abort_reason(exc)
            if abort_reason:
                stats["lookupFailed"] += 1
                stats["workspaceStopReason"] = abort_reason
                stats["workspaceScanComplete"] = False
                stats["lookupSkipped"] = len(candidates) - stats["lookupAttempted"]
                break
            if _cleanup_http_status(exc) == 404:
                stats["lookupMissing"] += 1
                if cursor:
                    cursor.inspect(clip_id, history=True)
                    cursor.save()
            else:
                stats["lookupFailed"] += 1
                stats["workspaceStopReason"] = "request_failed"
                stats["workspaceScanComplete"] = False
                stats["lookupSkipped"] = len(candidates) - stats["lookupAttempted"]
                break
            continue
        if not isinstance(clip, dict) or str(clip.get("id") or "") != clip_id:
            stats.update(workspaceScanComplete=False, workspaceStopReason="invalid_response",
                         lookupFailed=stats["lookupFailed"] + 1,
                         lookupSkipped=len(candidates) - stats["lookupAttempted"])
            break
        if cursor:
            cursor.inspect(clip_id, history=True)
            cursor.save()
        if getattr(client, "cleanup_control", None) is None:
            time.sleep(_WORKSPACE_LOOKUP_INTERVAL)
        if not _cleanup_short_clip(clip) or str(clip.get("id") or "") != clip_id:
            continue
        info = classify_upload_clip_name(str(clip.get("title") or "")) or {}
        row = _cleanup_row_from_clip(clip, info, "studio-workspace")
        rows.append(row)
        if cursor and clip_id in evidence.get("accountClipIds", set()):
            cursor.pending[clip_id] = dict(row)
            cursor.save()
    return rows, stats


_LEGACY_RECOVERY_PATTERNS = {"carrier_shard", "part", "uploaded_part"}
_LEGACY_RECOVERY_MAX_SECONDS = 45.0


def legacy_cleanup_candidate(row: Dict[str, Any]) -> bool:
    """允许恢复旧版遗留的短临时素材，但不放宽到泛化的 slice/seg 名称。

    必须同时满足：来自作品库、命中较独特的历代命名且时长不超过 45 秒。
    删除前还会再次向 Suno 核验，不能只信任本地请求文件。
    """
    try:
        duration = float(row.get("durationSec"))
    except (TypeError, ValueError):
        return False
    return bool(
        row.get("source") == "suno-library"
        and row.get("evidence") == "strong"
        and row.get("pattern") in _LEGACY_RECOVERY_PATTERNS
        and 0 < duration <= _LEGACY_RECOVERY_MAX_SECONDS
    )


def cleanup_song_count(rows: List[Dict[str, Any]]) -> int:
    songs = set()
    for row in rows:
        name = str(row.get("fileName") or row.get("title") or "").strip()
        m = re.search(r"^(.*?)_part\d+_", name, re.I)
        if m and m.group(1).strip():
            songs.add(m.group(1).strip().lower())
        elif name:
            songs.add(name.lower())
    return len(songs)


def load_clip_cleanup_rows(path: pathlib.Path) -> List[Dict[str, Any]]:
    """读取清理请求文件（兼容 1.0.6 旧格式的 clips/rows 数组）。
    新名单接受已核验当前账号的 15 秒短记录；旧名单保留原命名与来源限制。
    两类名单都必须在实际清理前重新核验线上时长。"""
    data = read_json(path, {}) or {}
    rows = data.get("clips") or data.get("rows") or [] if isinstance(data, dict) else (data if isinstance(data, list) else [])
    out: List[Dict[str, Any]] = []
    seen = set()
    known_ids = set(collect_local_run_evidence().get("knownClipIds") or set())
    for row in rows:
        if not isinstance(row, dict):
            continue
        clip_id = str(row.get("clipId") or row.get("clip_id") or "").strip()
        file_name = str(row.get("fileName") or row.get("file_name") or row.get("title") or "").strip()
        if not clip_id or clip_id in seen:
            continue
        info = classify_upload_clip_name(file_name)
        duration = _cleanup_duration(row.get("durationSec"))
        if row.get("cleanupRule") == _CLEANUP_DURATION_RULE:
            if not (row.get("ownershipConfirmed") is True and row.get("source") in {"suno-library", "studio-workspace"}
                    and duration is not None and duration <= 15):
                continue
            seen.add(clip_id)
            out.append({"clipId": clip_id, "fileName": file_name, **{key: row.get(key) for key in (
                "title", "source", "durationSec", "cleanupRule", "ownershipConfirmed")}})
            continue
        if not info or info.get("evidence") != "strong":
            continue
        legacy_recovered = bool(row.get("legacyRecovered"))
        if clip_id not in known_ids and not legacy_recovered:
            continue
        seen.add(clip_id)
        out.append({
            "clipId": clip_id,
            "fileName": file_name,
            "title": row.get("title"),
            "source": row.get("source"),
            "durationSec": row.get("durationSec"),
            "pattern": info.get("pattern"),
            "evidence": info.get("evidence"),
            "legacyRecovered": legacy_recovered,
        })
    return out




def find_covers_for_renders(client: SunoClient, render_ids: List[str], max_pages: int = 8) -> Dict[str, Any]:
    """在 Suno 账号里找出"翻唱版本"：metadata.type==gen 且 cover_clip_id 指向我们上传生成的渲染 id。
    这样无需复制链接，就能把一首歌的所有 AI 翻唱版本精确捞回来（每个都有 audio_url 可下载/试听）。"""
    wanted = set(x for x in (render_ids or []) if x)
    out: List[Dict[str, Any]] = []
    seen = set()
    if not wanted:
        return {"ok": True, "covers": [], "count": 0}
    for page in range(max_pages):
        data = client.api("GET", f"/api/feed/v2?is_liked=false&limit=20&page={page}", timeout=60)
        clips = data.get("clips") if isinstance(data, dict) else []
        if not isinstance(clips, list) or not clips:
            break
        for c in clips:
            md = c.get("metadata") if isinstance(c.get("metadata"), dict) else {}
            if md.get("type") == "gen" and md.get("cover_clip_id") in wanted:
                cid = str(c.get("id") or "").strip()
                if cid and cid not in seen:
                    seen.add(cid)
                    out.append({
                        "id": cid,
                        "title": c.get("title"),
                        "audioUrl": c.get("audio_url") or f"https://cdn1.suno.ai/{cid}.mp3",
                        "imageUrl": c.get("image_url"),
                        "createdAt": str(c.get("created_at") or "")[:19],
                        "sourceRenderId": md.get("cover_clip_id"),
                        "songUrl": f"https://suno.com/song/{cid}",
                    })
    return {"ok": True, "covers": out, "count": len(out)}


def _confirm_cleanup_candidate(row, evidence):
    """The explicit short-record rule includes ordinary songs, not unknown owners."""
    row["manifestConfirmed"] = row["clipId"] in evidence.get("knownClipIds", set())
    row["legacyRecovered"] = legacy_cleanup_candidate(row) and not row["manifestConfirmed"]
    row["ownershipConfirmed"] = (row.get("source") == "suno-library"
                                 or row["clipId"] in evidence.get("accountClipIds", set()))
    duration = _cleanup_duration(row.get("durationSec"))
    row["cleanupRule"] = _CLEANUP_DURATION_RULE
    return bool(row["ownershipConfirmed"] and duration is not None and duration <= 15)


def scan_uploaded_clips_for_cleanup(client: SunoClient, *, max_feed_pages: int = 100) -> Dict[str, Any]:
    """双源扫描：作品库 Feed + Studio Workspace（本机 manifest 反查核验）。
    返回当前账号 15 秒及以下的已完成短记录（包含普通短歌曲），带标题/时长/日期/来源。
    无法确认账号归属的 Workspace 条目仅供查看，不自动清理。"""
    log("[清理] 正在扫描 Suno 线上 15 秒及以下短记录（作品库 Feed + Studio Workspace 反查）")
    backfill_uploaded_clip_evidence()
    evidence = collect_local_run_evidence(strict_durable=True)
    limit = cleanup_protocol.BATCH_LIMIT
    cursor = getattr(client, "cleanup_cursor", None)
    def eligible(row):
        return _confirm_cleanup_candidate(row, evidence)
    inspected_ids: set[str] = set()
    feed_rows, feed_stats = scan_suno_library_slice_clips(
        client, max_pages=max_feed_pages, record_limit=limit, inspected_ids=inspected_ids)
    feed_ids = inspected_ids | {row["clipId"] for row in feed_rows}
    feed_abort = str(feed_stats.get("feedStopReason") or "")
    feed_inspected = int(feed_stats.get("clipsInspected") or 0)
    if feed_abort not in {"complete", "page_limit", "batch_limit"}:
        workspace_rows = []
        workspace_stats = {
            "lookupAttempted": 0, "lookupMissing": 0, "lookupFailed": 0,
            "lookupSkipped": len(set(evidence.get("knownClipIds") or set()) - feed_ids),
            "workspaceScanComplete": False, "workspaceStopReason": feed_abort,
        }
    else:
        workspace_rows, workspace_stats = scan_workspace_evidence_clips(
            client, evidence, skip_ids=feed_ids, record_limit=max(0, limit - feed_inspected),
            scan_offset=feed_inspected)
    rows = list({row["clipId"]: row for row in (
        list(cursor.pending.values()) if cursor else []) + feed_rows + workspace_rows}.values())
    deletable: List[Dict[str, Any]] = []
    review: List[Dict[str, Any]] = []
    for row in rows:
        if eligible(row):
            deletable.append(row)
        else:
            review.append(row)
    deletable = deletable[:limit]
    records_inspected = feed_inspected + int(workspace_stats.get("lookupAttempted") or 0)
    batch_limit_reached = records_inspected >= limit
    feed_count = sum(1 for row in deletable if row.get("source") == "suno-library")
    workspace_count = sum(1 for row in deletable if row.get("source") == "studio-workspace")
    scan_complete = bool(feed_stats.get("feedScanComplete")) and bool(workspace_stats.get("workspaceScanComplete"))
    log(
        f"[清理] {'扫描完成' if scan_complete else '扫描未完整完成，仅列出已核验结果'}："
        f"可清理 {len(deletable)} 条（Feed {feed_count} / Workspace {workspace_count}），"
        f"需人工确认 {len(review)} 条"
    )
    return {
        **(cursor.summary() if cursor else {}),
        "cleanupScanOk": True,
        "batchLimit": limit,
        "scanLimit": limit,
        "cleanupRule": _CLEANUP_DURATION_RULE,
        "total": len(deletable),
        "songCount": cleanup_song_count(deletable),
        "clips": deletable,
        "reviewTotal": len(review),
        "reviewClips": review[:50],
        "coverageNotice": "仅检查作品库及本机有记录的历史素材；换电脑或历史证据缺失时，无法保证找齐所有 Workspace 碎片。",
        # Preserve the existing UI/diagnostic schema; longer/unknown durations
        # are excluded before building candidates, not counted as deletions.
        "protectedCount": 0,
        "scanStats": {
            **feed_stats,
            **workspace_stats,
            "scanAbortReason": next((str(reason) for reason in (
                feed_stats.get("feedStopReason"), workspace_stats.get("workspaceStopReason")
            ) if reason not in {"", "complete", "page_limit", "batch_limit"}), ""),
            "batchLimitReached": batch_limit_reached,
            "scanLimitReached": batch_limit_reached,
            "recordsInspected": records_inspected,
            "durableEvidenceCount": int(evidence.get("durableEvidenceCount") or 0),
            "scanComplete": scan_complete,
        },
    }


def cleanup_uploaded_clips(client: SunoClient, request_path: pathlib.Path) -> Dict[str, Any]:
    """Revalidate each candidate, submit once, verify outcome; never guess success."""
    rows = load_clip_cleanup_rows(request_path) if request_path.exists() else []
    rows = list({str(row.get("clipId")): row for row in rows if row.get("clipId")}.values())
    if len(rows) > cleanup_protocol.BATCH_LIMIT:
        raise RuntimeError(f"本次名单超过 {cleanup_protocol.BATCH_LIMIT} 条，请重新扫描；每次最多清理 {cleanup_protocol.BATCH_LIMIT} 条。")
    collect_local_run_evidence(strict_durable=True)
    remaining = {str(row["clipId"]): dict(row) for row in rows}
    cursor = getattr(client, "cleanup_cursor", None)
    control = getattr(client, "cleanup_control", None)
    skipped = 0
    deleted = 0
    stop_reason = ""
    protected: List[Dict[str, Any]] = []

    def pending(row, reason):
        remaining[str(row["clipId"])] = {**row, "cleanupState": reason}

    size = cleanup_protocol.DELETE_BATCH_SIZE
    batches = (len(rows) + size - 1) // size
    for start in range(0, len(rows), size):
        batch = []
        try:
            if start and control is not None:
                control.wait(cleanup_protocol.BATCH_PAUSE, stage="batch-wait", current=start, total=len(rows),
                             deleted=deleted, batch=start // size + 1, batches=batches)
        except cleanup_protocol.CleanupStopped as exc:
            stop_reason = exc.cleanup_reason
            break
        # Revalidate only the next small batch, immediately before its POST.
        for index, row in enumerate(rows[start:start + size]):
            cid = str(row["clipId"])
            try:
                cleanup_protocol.checkpoint(client, "verifying", start + index, len(rows),
                                            deleted=deleted, batch=start // size + 1, batches=batches)
                clip = client.api("GET", f"/api/clip/{cid}", timeout=20)
            except Exception as exc:
                if _cleanup_http_status(exc) != 404:
                    reason = _cleanup_scan_abort_reason(exc) or "request_failed"
                    pending(row, reason)
                    stop_reason = reason
                    break
                skipped += 1
                remaining.pop(cid, None)
                protected.append({**row, "cleanupState": "unavailable"})
                if cursor:
                    cursor.resolved([cid])
                continue
            metadata = clip.get("metadata") if isinstance(clip, dict) else None
            info = classify_upload_clip_name(str(clip.get("title") or "")) if isinstance(clip, dict) else None
            valid = bool(isinstance(clip, dict) and str(clip.get("id") or "") == cid
                and _cleanup_short_clip(clip)
                and str(clip.get("title") or "") == str(row.get("fileName") or row.get("title") or ""))
            if valid and row.get("cleanupRule") != _CLEANUP_DURATION_RULE:
                valid = bool(metadata.get("type") == "upload" and info and info.get("evidence") == "strong")
                if valid and row.get("legacyRecovered"):
                    valid = legacy_cleanup_candidate(_cleanup_row_from_clip(clip, info, "suno-library"))
            if not valid:
                skipped += 1
                remaining.pop(cid, None)
                protected.append({**row, "cleanupState": "protected"})
                if cursor:
                    if isinstance(clip, dict) and clip.get("id") == cid and clip.get("is_trashed") is True:
                        cursor.deleted([cid])
                    else:
                        cursor.resolved([cid])
                continue
            batch.append(row)
        if stop_reason:
            break
        if batch:
            try:
                cleanup_protocol.checkpoint(client, "cleaning", start, len(rows), deleted=deleted,
                                            batch=start // size + 1, batches=batches)
                client.api("POST", "/api/gen/trash",
                           {"trash": True, "clip_ids": [row["clipId"] for row in batch]}, timeout=20)
            except Exception as exc:
                reason = _cleanup_scan_abort_reason(exc) or "request_failed"
                for row in batch:
                    pending(row, "result_unknown")
                # Global failures/cancel must stop immediately, never fan out.
                if reason != "request_failed":
                    stop_reason = reason
                    break
                # A lost response may hide successful server processing. GET once,
                # but never repeat POST blindly, and stop after this batch.
                stop_reason = reason
            confirmed = []
            for index, row in enumerate(batch):
                cid = str(row["clipId"])
                try:
                    cleanup_protocol.checkpoint(client, "checking-results", start + index,
                                                len(rows), deleted=deleted, batch=start // size + 1, batches=batches)
                    clip = client.api("GET", f"/api/clip/{cid}", timeout=20)
                except Exception as exc:
                    reason = _cleanup_scan_abort_reason(exc) or "request_failed"
                    pending(row, "result_unknown")
                    stop_reason = reason
                    break
                if isinstance(clip, dict) and str(clip.get("id") or "") == cid and clip.get("is_trashed") is True:
                    deleted += 1
                    confirmed.append(cid)
                    remaining.pop(cid, None)
                else:
                    pending(row, "not_confirmed")
                    stop_reason = stop_reason or "invalid_response"
            # Only verified outcomes may remove durable evidence.
            if confirmed:
                if cursor:
                    cursor.deleted(confirmed)
                try:
                    forget_uploaded_clips(confirmed)
                except Exception:
                    log("[清理索引] 已核验线上结果，但本地索引未更新；重新扫描可核对，不要重复删除。")
            if stop_reason:
                break
    reason = stop_reason or ("complete" if not remaining else "invalid_response")
    result = {
        "batchLimit": cleanup_protocol.BATCH_LIMIT,
        "deleteBatchSize": size, "batches": batches,
        **(cursor.summary() if cursor else {}),
        "cleanupOk": not remaining and not stop_reason,
        "total": len(rows), "deleted": deleted, "failed": len(remaining),
        "failedItems": list(remaining.values()), "remainingClips": list(remaining.values()),
        "protectedClips": protected, "protectedSkipped": skipped, "verificationSkipped": skipped,
        "stopReason": reason, "partial": bool(remaining) or bool(stop_reason),
        "message": cleanup_protocol.MESSAGES.get(reason, cleanup_protocol.MESSAGES["request_failed"]),
        "retryAfterSeconds": getattr(control, "retry_after", 0),
    }
    if control is not None:
        control.progress("finished", len(rows) - len(remaining), len(rows), deleted=deleted, remaining=len(remaining))
    return result


def make_clip(row: Dict[str, Any], bps: float, color: str) -> tuple[Dict[str, Any], str]:
    src_dur = float(row["duration"])
    start = float(row["timelineStartSec"]) * bps
    end = float(row["timelineEndSec"]) * bps
    # 普通逐段上传每个 clip 都从自己的第 0 秒开始读；单载体路径则让
    # 多个时间线 clip 复用同一个长音频源，从 carrierStartSec 指定的位置读。
    read_start_beats = max(
        0.0,
        float(row.get("carrierStartSec") or row.get("readStartSec") or 0.0) * bps,
    )
    source_duration_sec = max(
        src_dur,
        float(row.get("carrierDurationSec") or row.get("sourceDurationSec") or src_dur),
    )
    marker_hash = "warp_" + uuid.uuid4().hex
    clip = {
        "type": "audio",
        "streaming": False,
        "name": row["fileName"],
        "color": color,
        "amplitude": float(row.get("amplitude", 1.0)),
        "transposition": 0,
        "readStartBeats": read_start_beats,
        "fadeInBeats": float(row.get("fadeInSec") or 0) * bps,
        "fadeOutBeats": float(row.get("fadeOutSec") or 0) * bps,
        "fadeInCurve": 1,
        "fadeOutCurve": 1,
        "startBeats": start,
        "endBeats": end,
        "loop": {"startBeats": 0, "endBeats": source_duration_sec * bps, "enabled": False},
        "warp": {"enabled": False, "awaitingAnalysis": True, "markersHash": marker_hash},
        "id": str(uuid.uuid4()),
        "clipId": row.get("clipId"),
        "uploadId": None,
        "mute": False,
        "reversed": False,
        "awaitingContentAlignment": False,
    }
    return clip, marker_hash


def downbeats(bps: float, start: float, end: float) -> list[list[float | int]]:
    beats = []
    b = int(start)
    while b < int(end):
        beats.append([b / bps - start / bps, ((b % 4 + 4) % 4) + 1])
        b += 1
    return beats


def load_template_state() -> Dict[str, Any]:
    data = read_json(TEMPLATE_FILE, None)
    if not isinstance(data, dict) or not isinstance(data.get("state"), dict):
        raise RuntimeError("缺少 Studio state 模板")
    return copy.deepcopy(data["state"])


def create_project(client: SunoClient, title: str) -> str:
    data = client.api("POST", "/api/studio/create-project?title=" + urllib.parse.quote(title, safe=""), {}, timeout=90)
    project_id = str(data.get("id") or data.get("project_id") or "")
    if not project_id:
        raise RuntimeError(f"创建 Studio 工程失败: {data}")
    log(f"[工程] 已创建 Suno Studio 工程：{project_id}")
    return project_id


def _poll_render_clip(
    client: SunoClient,
    clip_id: str,
    log_prefix: str,
    max_checks: int = 120,
    interval_sec: float = 5.0,
    missing_limit: int = 6,
) -> Optional[Dict[str, Any]]:
    """等待 Studio 渲染进入终态；只把 complete/error 当作真正结束。

    Suno 有时会先返回 queued，随后直接把失败任务从 feed 中移除。如果继续按
    原来的十分钟上限盲等，用户只会看到进度卡住。连续多次找不到任务时应尽快
    报出平台导出失败，由上层保留 Studio 工程并给出可重试提示。
    """
    final_clip: Optional[Dict[str, Any]] = None
    ever_seen = False
    missing_checks = 0
    missing_limit = max(1, int(missing_limit))
    for index in range(max(1, int(max_checks))):
        feed = client.api(
            "POST",
            "/api/feed/v3",
            {"filters": {"ids": {"presence": "True", "clipIds": [clip_id]}}, "limit": 1},
            timeout=60,
        )
        clips = feed.get("clips") or [] if isinstance(feed, dict) else []
        if clips:
            final_clip = clips[0]
            ever_seen = True
            missing_checks = 0
            status = str(final_clip.get("status") or "").lower()
            log(
                f"[{log_prefix}] 第 {index + 1} 次检查："
                f"状态={status_text(status)}，音频={bool(final_clip.get('audio_url'))}"
            )
            if status in ("complete", "error", "failed"):
                return final_clip
        else:
            missing_checks += 1
            log(
                f"[{log_prefix}] 第 {index + 1} 次检查："
                f"未找到 Full Song 任务（连续 {missing_checks} 次）"
            )
            if missing_checks >= missing_limit:
                if ever_seen:
                    raise RuntimeError(
                        f"Full Song 任务已从 Suno 队列中消失：{clip_id}。"
                        "这通常表示平台拒绝或导出失败，Studio 工程已保留，可稍后重试。"
                    )
                raise RuntimeError(
                    f"Suno 队列中始终找不到 Full Song 任务：{clip_id}。"
                    "请刷新登录状态后重试。"
                )
        if interval_sec > 0:
            time.sleep(interval_sec)
    return final_clip


_LIBRARY_STATUS_KEY = "_fengling_library_export_status"


def _song_page_available(clip_id: str, timeout_sec: float = 4.0) -> bool:
    """确认公开歌曲页真实存在，避免只按 ID 拼 URL 后打开 404 页面。"""
    if not clip_id:
        return False
    url = f"https://suno.com/song/{urllib.parse.quote(clip_id, safe='')}"
    req = urllib.request.Request(
        url,
        method="GET",
        headers={"User-Agent": "Mozilla/5.0 FenglingStudio", "Accept": "text/html"},
    )
    try:
        with urllib.request.urlopen(req, timeout=max(1.0, float(timeout_sec))) as resp:
            return int(getattr(resp, "status", 200) or 200) == 200
    except urllib.error.HTTPError:
        return False
    except Exception:
        # 页面探针只作正向确认；网络抖动不能把已渲染作品反判为失败。
        return False


def _wait_for_library_song(
    client: SunoClient,
    clip_id: str,
    log_prefix: str,
    max_checks: int = 12,
    interval_sec: float = 5.0,
) -> Optional[Dict[str, Any]]:
    """等待真实歌曲页可访问；超时返回 None，不把已渲染作品反判为失败。"""
    for index in range(max(1, int(max_checks))):
        try:
            data = client.api("GET", "/api/feed/v2?is_liked=false&limit=20&page=0", timeout=20)
        except Exception as exc:
            # Library 是延迟索引的软信号；查询失败不能推翻已经完成的渲染结果。
            data = {}
            log(f"[{log_prefix}] 第 {index + 1} 次检查作品列表失败，继续确认歌曲页面：{exc}")
        clips = data.get("clips") or [] if isinstance(data, dict) else []
        matched: Optional[Dict[str, Any]] = None
        for clip in clips:
            if not isinstance(clip, dict) or str(clip.get("id") or "") != clip_id:
                continue
            matched = clip
            metadata = clip.get("metadata") if isinstance(clip.get("metadata"), dict) else {}
            if str(clip.get("status") or "").lower() != "complete":
                break
            current_type = str(metadata.get("type") or "").lower()
            if current_type == "rendered_context_window":
                log(f"[{log_prefix}] 已确认完整歌曲进入 Suno 作品库：{clip_id}")
                return clip
            log(
                f"[{log_prefix}] 第 {index + 1} 次检查：作品正在同步，"
                f"临时状态={current_type or 'unknown'}"
            )
            break
        if _song_page_available(clip_id):
            log(f"[{log_prefix}] 已确认歌曲页面可以访问：{clip_id}")
            return matched or {"id": clip_id, "status": "complete"}
        if matched is None:
            log(f"[{log_prefix}] 第 {index + 1} 次检查：作品尚在同步，继续等待")
        if interval_sec > 0 and index + 1 < max(1, int(max_checks)):
            time.sleep(interval_sec)
    log(f"[{log_prefix}] 最终作品已生成，Suno 仍在同步歌曲页面：{clip_id}")
    return None


def export_full_song_to_library(
    client: SunoClient,
    state: Dict[str, Any],
    title: str,
    project_id: str,
    version_id: Optional[str],
    start_beats: float,
    end_beats: float,
    bps: float,
    out_dir: pathlib.Path,
    file_prefix: str = "render_state",
    log_prefix: str = "渲染",
    require_library: bool = True,
) -> tuple[Dict[str, Any], Dict[str, Any]]:
    """按 Suno Studio 的 Full Song 方式导出。

    ``require_library=False`` 仅供诊断临时渲染使用。客户侧会等待真实歌曲页；
    如果 Suno 索引较慢，则返回“已生成、同步中”，不把已完成渲染误报为失败。
    """
    if not project_id:
        raise RuntimeError("Full Song 导出缺少 Studio 工程编号")
    if not version_id:
        raise RuntimeError("Full Song 导出缺少 Studio 工程版本编号")
    # 必须使用网页已验证的“导出完整歌曲”参数。fullsong_export +
    # project_id=default 只会生成短暂渲染对象，最终 /song/{id} 为 404；
    # rendered_context_window + 真实工程编号才会把成品写入 Library。
    payload = {
        "title": title,
        "lyrics": "",
        "state": state,
        "project_id": project_id,
        "from_studio_project_id": project_id,
        "start_beats": start_beats,
        "end_beats": end_beats,
        "downbeats": downbeats(bps, start_beats, end_beats),
        "web_client_pathname": "/studio",
        "export_mode": "rendered_context_window",
    }
    write_json(out_dir / f"{file_prefix}_payload.json", payload)
    log(f"[{log_prefix}] 正在导出完整歌曲到 Suno 作品库")
    response = client.api("POST", "/api/studio/render-state", payload, timeout=180)
    write_json(out_dir / f"{file_prefix}_response.json", response)
    clip_id = str(response.get("id") or "") if isinstance(response, dict) else ""
    if not clip_id:
        raise RuntimeError(f"Full Song 导出没有返回歌曲编号：{response}")
    log(f"[{log_prefix}] Full Song 已排队：{clip_id}")
    terminal = _poll_render_clip(client, clip_id, log_prefix)
    if not terminal or str(terminal.get("status") or "").lower() != "complete":
        message = terminal.get("error_message") if isinstance(terminal, dict) else None
        raise RuntimeError(
            f"Full Song 导出未完成：status="
            f"{(terminal or {}).get('status') or 'unknown'}"
            + (f"；{message}" if message else "")
        )
    write_json(out_dir / f"{file_prefix}_final_clip.json", terminal)
    if not str(terminal.get("audio_url") or "").strip():
        raise RuntimeError(f"Full Song 已完成，但缺少音频地址：{clip_id}")
    if not require_library:
        log(f"[{log_prefix}] 临时渲染已完成（尚未确认进入作品库）：{clip_id}")
        result = dict(terminal)
        result[_LIBRARY_STATUS_KEY] = "not_required"
        return response, result
    library_clip = _wait_for_library_song(client, clip_id, log_prefix)
    if library_clip is not None:
        write_json(out_dir / f"{file_prefix}_library_clip.json", library_clip)
        # 列表里可能还是 queued/studio_export 的瞬时副本；渲染终态才是
        # status/audio_url 的权威来源，不能被延迟索引状态覆盖。
        result = dict(library_clip)
        result["id"] = terminal.get("id") or result.get("id")
        result["status"] = terminal.get("status") or result.get("status")
        result["audio_url"] = terminal.get("audio_url") or result.get("audio_url")
        for key, value in terminal.items():
            if key not in result:
                result[key] = value
        result[_LIBRARY_STATUS_KEY] = "confirmed"
        return response, result
    result = dict(terminal)
    result[_LIBRARY_STATUS_KEY] = "pending"
    return response, result


def assemble_render(client: SunoClient, rows: List[Dict[str, Any]], title: str, out_dir: pathlib.Path, render: bool = True) -> Dict[str, Any]:
    _guard("check_assemble")  # Studio 拼装入口多点校验（软模式失败不拦）
    project_id = create_project(client, title)
    state = load_template_state()
    bps = float((state.get("timing") or {}).get("bps") or 2.0)
    tracks = state.get("tracks") or []
    if not tracks:
        raise RuntimeError("Studio 模板没有轨道")
    base_track = copy.deepcopy(tracks[0])
    track_rows: Dict[str, List[Dict[str, Any]]] = {}
    for row in rows:
        track_key = str(row.get("trackKey") or row.get("trackIndex") or "0")
        track_rows.setdefault(track_key, []).append(row)
    assembled_tracks: List[Dict[str, Any]] = []
    regs = {}
    palette = ["#02AF4A", "#7C5CFC", "#FF8A3D", "#2D9CDB"]
    for track_position, (track_key, grouped_rows) in enumerate(track_rows.items()):
        track = copy.deepcopy(base_track)
        track["id"] = str(uuid.uuid4())
        track["name"] = str(grouped_rows[0].get("trackName") or f"Auto Mix {track_position + 1}")
        track["clips"] = []
        track["color"] = palette[track_position % len(palette)]
        for row in grouped_rows:
            clip, marker_hash = make_clip(row, bps, track["color"])
            track["clips"].append(clip)
            regs[marker_hash] = {"0": 0}
        assembled_tracks.append(track)
    state["tracks"] = assembled_tracks
    state["markersRegistry"] = regs
    total_sec = max(float(r["timelineEndSec"]) for r in rows)
    end_beats = total_sec * bps
    if isinstance(state.get("loop"), dict):
        state["loop"]["startBeats"] = 0
        state["loop"]["endBeats"] = max(8, end_beats)
        state["loop"]["enabled"] = False
    payload = {"project_id": project_id, "state": state, "title": title}
    write_json(out_dir / "save_project_payload.json", payload)
    log(f"[工程] 正在把 {len(rows)} 个片段拼接到时间线，总时长 {total_sec:.2f} 秒")
    save = client.api("POST", "/api/studio/save-project", payload, timeout=120)
    write_json(out_dir / "save_project_response.json", save)
    render_resp = None
    final_clip = None
    rid = None
    if render:
        version_id = save.get("version_id") if isinstance(save, dict) else None
        render_resp, final_clip = export_full_song_to_library(
            client=client,
            state=state,
            title=title,
            project_id=project_id,
            version_id=version_id,
            start_beats=0,
            end_beats=end_beats,
            bps=bps,
            out_dir=out_dir,
            file_prefix="render_state",
            log_prefix="渲染",
        )
        rid = render_resp.get("id") if isinstance(render_resp, dict) else None
    return {
        "projectId": project_id,
        "versionId": save.get("version_id") if isinstance(save, dict) else None,
        "render": render_resp,
        "finalClip": final_clip,
        "clipCount": len(rows),
        "totalSeconds": total_sec,
    }


def load_saved_login() -> Dict[str, Any]:
    data = read_json(TOKEN_FILE, {}) or {}
    token = str(data.get("token") or "")
    if len(token) < 80:
        raise RuntimeError(f"没有可用的 Suno 登录状态，请先登录。token路径：{TOKEN_FILE}")
    return data


def open_url(url: str) -> None:
    try:
        if compat.IS_WINDOWS:
            compat.open_url_default(url)
        else:
            subprocess.run(["/usr/bin/open", url], check=False)
    except Exception:
        pass


def _install_sigterm_handler() -> None:
    """web_app 停止上传时真正结束整个进程。

    已实测 ThreadPoolExecutor 在主线程收到 KeyboardInterrupt 后仍会等待
    正在 429 sleep 的 worker，界面看似停止，后台却继续消耗账号限流窗。
    已成功行每次都原子落盘，因此先给 finally 1 秒收尾，随后强制退出
    比无限等工作线程更安全。
    """
    def _handler(signum, frame):
        force_exit = threading.Timer(1.0, lambda: os._exit(143))
        force_exit.daemon = True
        force_exit.start()
        raise KeyboardInterrupt()
    try:
        signal.signal(signal.SIGTERM, _handler)
    except Exception:
        pass


def main() -> int:
    _install_sigterm_handler()
    run_started_at = time.time()
    parser = argparse.ArgumentParser(description="No-license Suno upload dev backend")
    parser.add_argument("source", nargs="?")
    parser.add_argument("--source-list", default="")
    parser.add_argument("--title", default=None)
    parser.add_argument("--work-dir", default=str(APP_ROOT / "derived/auto_recut_run"))
    parser.add_argument("--history-id", default="")
    parser.add_argument("--workflow", choices=["standard", "fast-restore", "perfect"], default="standard")
    parser.add_argument("--target-sec", type=float, default=5.4)
    parser.add_argument("--max-sec", type=float, default=5.5)
    parser.add_argument("--split-mode", choices=["remote", "smart", "even", "random", "lyric"], default="smart")
    parser.add_argument("--search-sec", type=float, default=1.0)
    parser.add_argument("--overlap-sec", type=float, default=0.08)
    parser.add_argument("--remote-cut-url", default=os.environ.get("JINYIN_REMOTE_CUT_URL", ""))
    parser.add_argument("--remote-cut-api-key", default=os.environ.get("JINYIN_REMOTE_CUT_API_KEY", ""))
    parser.add_argument("--no-remote-fallback", action="store_true")
    parser.add_argument("--upload-retry-attempts", type=int, default=2)
    parser.add_argument("--retry-split-max-depth", type=int, default=6)
    parser.add_argument("--retry-split-min-sec", type=float, default=1.8)  # [对齐3.1] 0.8→1.8：切到1.8s就停,少切碎、大幅减请求量(3.1同值)
    parser.add_argument("--retry-chunk-sec", type=float, default=2.5)  # Win 3.1 版权失败定长切片
    parser.add_argument("--rand-min-sec", type=float, default=5.0)
    parser.add_argument("--rand-max-sec", type=float, default=5.6)
    parser.add_argument("--lyric-max-sec", type=float, default=6.0)
    parser.add_argument("--three-split-max-depth", type=int, default=2)
    parser.add_argument("--upload-concurrency", type=int, default=6)
    parser.add_argument("--scan-uploaded-clips", action="store_true")
    parser.add_argument("--cleanup-control", default="")
    parser.add_argument("--cleanup-progress", default="")
    parser.add_argument("--delete-uploaded-clips", default="")
    parser.add_argument("--find-covers", default="")
    parser.add_argument("--no-render", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--fast-restore-self-test", action="store_true")
    parser.add_argument("--restore-speed", type=float, default=2.0)
    parser.add_argument("--restore-fallback-speed", type=float, default=4.0)
    parser.add_argument("--restore-pitch", type=int, default=0)
    parser.add_argument("--warp-subdivisions", type=int, default=16)
    parser.add_argument("--restore-duration-tol-pct", type=float, default=0.06)
    parser.add_argument("--carrier-chunk-sec", type=float, default=5.1)
    parser.add_argument("--carrier-guard-sec", type=float, default=0.08)
    parser.add_argument("--carrier-max-sec", type=float, default=5.2)
    parser.add_argument("--carrier-shard-size", type=int, default=2)
    # [2026-07-19 切分兜底] 2X/4X 整曲双拦后，默认自动进入 2X+10秒切分保底通道；
    # --no-slice-fallback 可关掉（回到旧行为：双拦直接报错）。
    parser.add_argument("--no-slice-fallback", dest="slice_fallback", action="store_false", default=True)
    args = parser.parse_args()
    APP_ROOT.mkdir(parents=True, exist_ok=True)
    if args.self_test:
        print(json.dumps({"ok": True, "appRoot": str(APP_ROOT), "tokenFile": str(TOKEN_FILE), "ffmpeg": find_ffmpeg(), "template": TEMPLATE_FILE.exists(), "defaultSplitMode": "smart", "defaultTargetSec": 5.4, "defaultMaxSec": 5.5, "defaultOverlapSec": 0.08, "remoteCutConfigured": bool(args.remote_cut_url), "supportsSourceList": True, "supportsRecoverySplit": True, "supportsCleanup": True, "numpyAvailable": np is not None, "requestsAvailable": requests is not None, "httpTransport": "requests-session" if requests is not None else "urllib", "supportsCopyrightRecut": True, "supportsAuthHotRefresh": True, "supportsAdaptiveConcurrency": True, "supportsSubmitWindowGate": True, "submitWindowGateDefault": _SUBMIT_QUOTA_ENABLED, "fastInitSpacingSec": _SUBMIT_QUOTA_GATE.fast_spacing_sec, "submitRequestSpacingSec": _SUBMIT_REQUEST_PACER.interval, "processPollGateSec": float(os.environ.get("SUNO_PROCESS_POLL_GATE_SEC", "0.75")), "supportsActiveClerkRefresh": True, "supportsLateQuietSplit": np is not None, "supportsResumeUpload": True, "supportsFastRestore": True, "supportsPerfectUpload": True, "defaultCustomerUploadMode": "fast"}, ensure_ascii=False, indent=2))
        return 0
    if args.fast_restore_self_test:
        import fast_restore_mac
        return fast_restore_mac.selftest(sys.modules[__name__])
    # 防破解守卫初始化（子进程里也 init，硬模式才有意义；软模式失败只 log 不拦）。
    if license_guard is not None:
        try:
            license_guard.initialize()
        except SystemExit:
            raise
        except Exception:
            pass

    if args.find_covers:
        ctx = load_saved_login()
        client = SunoClient(str(ctx["token"]), str(ctx.get("deviceId") or ""))
        ids = [x.strip() for x in args.find_covers.split(",") if x.strip()]
        print(json.dumps(find_covers_for_renders(client, ids), ensure_ascii=False), flush=True)
        return 0

    if args.scan_uploaded_clips or args.delete_uploaded_clips:
        ctx = load_saved_login()
        client = SunoClient(str(ctx["token"]), str(ctx.get("deviceId") or ""))
        if not args.cleanup_control or not args.cleanup_progress:
            raise RuntimeError("请从风聆的清理页面发起扫描，旧清理入口已停用。")
        client.cleanup_control = cleanup_protocol.CleanupControl(args.cleanup_control, args.cleanup_progress, TOKEN_FILE)
        client.cleanup_control.check()
        from cleanup_cursor import CleanupCursor
        client.cleanup_cursor = CleanupCursor(APP_ROOT / "cleanup-scans" / (client.cleanup_control.account + ".json"),
            client.cleanup_control.account,
            reset=bool(args.scan_uploaded_clips and client.cleanup_control.initial.get("resetScan")))
        if args.scan_uploaded_clips:
            result = scan_uploaded_clips_for_cleanup(client)
        else:
            result = cleanup_uploaded_clips(client, pathlib.Path(args.delete_uploaded_clips).expanduser().resolve())
        result["retryAfterSeconds"] = client.cleanup_control.retry_after
        print(json.dumps(result, ensure_ascii=False), flush=True)
        return 0

    source_items: List[Dict[str, Any]] = []
    src: Optional[pathlib.Path] = None
    if args.source_list:
        if args.workflow != "standard":
            raise SystemExit("当前极速整曲流程只支持单个音频文件，不支持预切片清单")
        source_list_path = pathlib.Path(args.source_list).expanduser().resolve()
        source_items = load_source_list(source_list_path)
    else:
        if not args.source:
            raise SystemExit("源文件不存在: 未选择音频")
        src = pathlib.Path(args.source).expanduser().resolve()
        if not src.exists():
            raise SystemExit(f"源文件不存在: {src}")
    ctx = load_saved_login()
    client = SunoClient(str(ctx["token"]), str(ctx.get("deviceId") or ""))
    work_base = pathlib.Path(args.work_dir).expanduser().resolve()

    # [移植自2.3.2] 断点续传：单源模式下先找同一源文件、未跑完的上一次 run 目录，命中就复用它（沿用它的
    # 切片和已落盘进度），只补没传的段；没命中/或走源清单模式则新开一个带时间戳的目录从头来。
    # 续传默认开启；如需强制从头传，设环境变量 SUNO_NO_RESUME=1（不新增 CLI 参数，保持现有命令行不变）。
    resume_enabled = os.environ.get("SUNO_NO_RESUME", "0") != "1"
    resume_dir: Optional[pathlib.Path] = None
    fast_restore_module = None
    perfect_upload_module = None
    if args.workflow == "fast-restore":
        import fast_restore_mac as fast_restore_module
    elif args.workflow == "perfect":
        import carrier_shards_standard_mac as perfect_upload_module
    if src is not None and resume_enabled:
        if fast_restore_module is not None:
            resume_dir = fast_restore_module.find_resume_run(sys.modules[__name__], work_base, src)
        else:
            resume_dir = find_resume_run(work_base, src)
    if resume_dir is not None:
        out_dir = resume_dir
        log(f"[续传] 发现未完成的上次任务，继续跑：{out_dir}")
    else:
        stamp = time.strftime("%Y%m%d_%H%M%S")
        out_dir = work_base / stamp
    out_dir.mkdir(parents=True, exist_ok=True)
    title_seed = pathlib.Path(str(source_items[0]["name"])).stem if source_items else (src.stem if src else "风聆Studio")
    title = args.title or title_seed
    # 将本次历史记录与真实 run 目录做精确关联。历史页后续只会
    # 在受控运行目录中读这个文件，用来恢复“云端已完成、本地后续失败”
    # 的任务。不把卡密、Token、Cookie 或授权地址写入运行证据。
    history_id = str(args.history_id or "").strip()
    if history_id and re.fullmatch(r"[0-9A-Za-z-]{8,96}", history_id):
        write_json(out_dir / "RUN_STATE.json", {
            "schemaVersion": 1,
            "historyId": history_id,
            "startedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
        })
    if fast_restore_module is not None:
        assert src is not None
        _guard("check_main")
        fast_restore_module.run(sys.modules[__name__], args, client, src, out_dir, title)
        return 0
    if perfect_upload_module is not None:
        assert src is not None
        _guard("check_main")
        perfect_upload_module.run(sys.modules[__name__], args, client, src, out_dir, title)
        return 0
    split_started_at = time.time()
    if resume_dir is not None and (out_dir / "split_manifest.json").exists():
        # 续传：直接复用上次的切片结果（切点/子段 wav 都在磁盘上），不再重切，保证时间轴口径一致。
        segments = load_segments_from_manifest(out_dir / "split_manifest.json")
        log(f"[续传] 复用上次切片清单：{len(segments)} 段")
    elif source_items:
        segments, _ = prepare_presplit_segments(source_items, out_dir)
    else:
        assert src is not None
        segments, _ = split_wav(
            src,
            out_dir,
            target_sec=args.target_sec,
            max_sec=args.max_sec,
            split_mode=args.split_mode,
            search_sec=args.search_sec,
            overlap_sec=args.overlap_sec,
            remote_cut_url=args.remote_cut_url,
            remote_cut_api_key=args.remote_cut_api_key,
            remote_fallback=not args.no_remote_fallback,
            rand_min_sec=args.rand_min_sec,
            rand_max_sec=args.rand_max_sec,
            lyric_max_sec=args.lyric_max_sec,
        )
    split_elapsed = time.time() - split_started_at
    _guard("check_main")  # 主流程每单校验一次（软模式失败不拦）
    total = len(segments)
    progress_path = out_dir / "uploaded_rows.progress.json"
    retry_attempts = max(1, int(args.upload_retry_attempts))

    # [移植自2.3.2] 断点续传：读回上次已成功上传的行（原子写的 progress.json），作为已覆盖时间线的基线；
    # rows 从这里预填，emit 新段时接着追加、继续原子落盘。
    resume_rows = load_progress_rows(progress_path)
    rows: List[Dict[str, Any]] = list(resume_rows)
    if resume_rows:
        log(f"[续传] 读回已上传进度 {len(resume_rows)} 段（跳过其覆盖的时间线，只补缺口）")

    def emit_uploaded_row(row: Dict[str, Any]) -> None:
        row["uploadOrder"] = len(rows) + 1
        rows.append(row)
        write_json(progress_path, sort_rows(rows))

    upload_started_at = time.time()
    skipped_segments = upload_all_with_recovery(
        client,
        segments,
        total,
        out_dir,
        emit_uploaded_row,
        retry_attempts=retry_attempts,
        three_split_max_depth=max(0, int(args.three_split_max_depth)),
        min_part_sec=0.6,
        concurrency=max(1, int(args.upload_concurrency)),
        # [移植自2.3.2] 切碎绕版权重切的递归下限与深度、overlap（用现有 CLI 参数，不新增）
        retry_split_min_sec=max(0.2, float(args.retry_split_min_sec)),
        retry_split_max_depth=max(1, int(args.retry_split_max_depth)),
        retry_overlap_sec=max(0.0, float(args.overlap_sec)) or 0.08,
        retry_chunk_sec=max(0.0, float(args.retry_chunk_sec)),
        resume_rows=list(rows),
    )
    upload_elapsed = time.time() - upload_started_at
    rows, duplicate_rows_removed = dedupe_exact_uploaded_rows(rows)
    if duplicate_rows_removed:
        log(f"[续传去重] 渲染前移除 {duplicate_rows_removed} 条完全重复的片段映射")
        write_json(progress_path, rows)
    if not rows:
        raise RuntimeError("所有片段都被 Suno 拒绝，没有可拼接的内容（这首歌版权拦得太死，建议换伴奏/去人声版或别的素材）")
    write_json(out_dir / "uploaded_rows.json", rows)
    render_started_at = time.time()
    result = assemble_render(client, rows, title, out_dir, render=not args.no_render)
    render_elapsed = time.time() - render_started_at
    final = dict(result.get("finalClip") or {})
    library_status = str(final.pop(_LIBRARY_STATUS_KEY, "confirmed") or "confirmed")
    rid = final.get("id") or ((result.get("render") or {}).get("id") if isinstance(result.get("render"), dict) else None)
    song_url_candidate = f"https://suno.com/song/{rid}" if rid else None
    song_url = song_url_candidate if rid and library_status == "confirmed" else None
    if os.environ.get("SUNO_NO_BROWSER_ON_UPLOAD", "0") != "1":
        if song_url:
            open_url(song_url)
        elif not rid:
            open_url("https://suno.com/studio")
    summary = {
        "workflow": "standard",
        "workDir": str(out_dir),
        "projectId": result.get("projectId"),
        "versionId": result.get("versionId"),
        "clipCount": result.get("clipCount"),
        "duplicateRowsRemoved": duplicate_rows_removed,
        "totalSeconds": result.get("totalSeconds"),
        "skippedCount": len(skipped_segments),
        "skippedSegments": [
            {"fileName": s.fileName, "timelineStartSec": round(s.timelineStartSec, 2), "timelineEndSec": round(s.timelineEndSec, 2)}
            for s in sorted(skipped_segments, key=lambda x: x.timelineStartSec)
        ],
        "renderId": rid,
        "status": final.get("status"),
        "audioUrl": final.get("audio_url"),
        "localAudioPath": None,
        "songUrl": song_url,
        "songUrlCandidate": song_url_candidate,
        "libraryExportStatus": library_status,
        "resultPageConfirmed": bool(song_url),
        "elapsedSeconds": round(time.time() - run_started_at, 3),
        "phaseSeconds": {
            "split": round(split_elapsed, 3),
            "upload": round(upload_elapsed, 3),
            "assembleRender": round(render_elapsed, 3),
            "download": 0.0,
        },
        "apiMetrics": client.metrics_snapshot(),
    }
    summary = persist_cloud_success_with_optional_download(
        out_dir,
        summary,
        render_id=rid,
        audio_url=final.get("audio_url"),
        log_label="最终 MP3 ",
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as exc:
        print(f"[错误] {exc}", flush=True)
        raise SystemExit(1)
