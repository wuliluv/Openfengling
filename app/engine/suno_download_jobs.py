"""Independent Suno download jobs, local conversion, and no-clobber saving.

Only the native directory chooser may supply ``set_output_directory``. This
module deliberately has no HTTP, upload, account, or licence dependencies.
Progress is a percentage of the current phase; None means indeterminate.
"""

from __future__ import annotations

import copy
import errno
import json
from contextlib import contextmanager
import math
import os
import platform_compat as compat
import re
import selectors
import shutil
import subprocess
import tempfile
import threading
import time
import unicodedata
import urllib.parse
import uuid
import wave
from pathlib import Path
from typing import Callable
from download_recovery import DownloadRecovery


def _exclusive_rename(source: Path, destination: Path) -> None:
    """Atomic no-replace rename; never emulate with check-then-replace."""
    if compat.IS_WINDOWS:
        os.rename(source, destination)
        return
    import ctypes
    import sys
    if sys.platform != "darwin":
        raise OSError(errno.ENOTSUP, "Atomic exclusive rename is unavailable")
    library = ctypes.CDLL(None, use_errno=True)
    operation = getattr(library, "renamex_np", None)
    if operation is None:
        raise OSError(errno.ENOTSUP, "Atomic exclusive rename is unavailable")
    operation.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
    operation.restype = ctypes.c_int
    # sys/stdio.h: RENAME_EXCL, supported since macOS 10.12. Filesystems may
    # decline this flag; failure must not weaken atomicity or no-clobber.
    if operation(os.fsencode(source), os.fsencode(destination), 0x00000004):
        code = ctypes.get_errno() or errno.EIO
        raise OSError(code, os.strerror(code))


def publish_no_clobber(source: Path, destination: Path) -> None:
    """Publish an already fsynced same-directory temporary file atomically.

    Link leaves the temporary file for caller cleanup; exclusive rename consumes
    it. Neither path overwrites an existing destination, including symlinks.
    """
    source, destination = Path(source), Path(destination)
    if source.parent.resolve(strict=True) != destination.parent.resolve(strict=True):
        raise OSError(errno.EXDEV, "Publish requires a same-directory temporary file")
    if compat.IS_WINDOWS:
        # FAT/exFAT and some network drives cannot create hard links.
        _exclusive_rename(source, destination)
        return
    try:
        os.link(source, destination)
    except OSError as error:
        if error.errno not in {errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV}:
            raise
        _exclusive_rename(source, destination)


MAX_SOURCE_BYTES = 80 * 1024 * 1024
MAX_DURATION_SECONDS = 12 * 60
MAX_OUTPUT_BYTES = 250 * 1024 * 1024
FFMPEG_TIMEOUT_SECONDS = 180.0
COPY_CHUNK_BYTES = 1024 * 1024
MAX_BATCH_SIZE = 10
MAX_DOWNLOAD_WORKERS = 5
MAX_CONVERSION_WORKERS = 2
_CONVERSION_SLOTS = threading.BoundedSemaphore(MAX_CONVERSION_WORKERS)
# A client-side click-storm guard, not a claim about the platform's recovery.
LOCAL_RATE_LIMIT_COOLDOWN_SECONDS = 60.0
_SAVED_CLEANUP_WARNING = "文件已保存，但下载临时文件未完全清理；已保存的歌曲不受影响。"
_DEMUXERS = {"mp3": "mp3", "wav": "wav", "flac": "flac", "ogg": "ogg",
             "m4a": "mov", "mp4": "mov", "aac": "aac"}
_ERRORS = {
    "BUSY": "正在处理一首歌曲，请完成或取消后再试。",
    "CLOSED": "下载服务已关闭，请重新打开软件。",
    "LICENSE_REQUIRED": "授权校验未通过，请检查风聆Studio 激活状态后重试。",
    "LICENSE_SERVICE_UNREACHABLE": "卡密没有问题，暂时连不上授权服务器，请检查网络或 VPN 后重试。",
    "LICENSE_SERVICE_ERROR": "授权服务器暂时没有给出明确结果，请稍后重试；卡密不需要更换。",
    "MACHINE_ID_UNAVAILABLE": "暂时读不到本机硬件信息，请稍后重试；卡密不需要更换。",
    "DOWNLOAD_UNAVAILABLE": "下载没有启动，请稍后重试。",
    "INVALID_FORMAT": "请选择 MP3 或 WAV 格式。",
    "INVALID_URL": "请粘贴有效的 Suno 歌曲链接。",
    "INVALID_BATCH": "请填写 1 至 10 个 Suno 歌曲链接。",
    "DUPLICATE_URL": "填写的歌曲链接有重复，请删掉重复链接后再下载。",
    "NO_FAILED_JOBS": "没有需要重试的失败歌曲。",
    "UNSUPPORTED_URL": "仅支持 Suno 歌曲链接。",
    "UNSAFE_URL": "该链接无法安全访问，请重新复制 Suno 歌曲链接。",
    "NOT_FOUND": "没有找到这首歌曲，请检查链接是否正确。",
    "UNAVAILABLE": "这首歌曲暂时无法下载，请确认它已公开并已生成完成。",
    "NETWORK_ERROR": "网络连接失败，请稍后重试。",
    "NETWORK_PROXY_FAILED": "电脑开着系统代理，但代理没有连通。请确认代理或加速软件正在运行，换一个节点后重试。",
    "NETWORK_DNS_FAILED": "找不到 Suno 的服务器地址，请检查网络，或换一个代理节点后重试。",
    "NETWORK_CERTIFICATE_FAILED": "安全证书校验没有通过。请先校准电脑的日期和时间再重试；仍不行请换一个代理节点。",
    "NETWORK_INTERRUPTED": "连接 Suno 时被中断，多半是代理节点或网络线路不稳定，请换一个节点后重试。",
    "NETWORK_UNREACHABLE": "当前网络连不上 Suno，请检查网络；需要代理的，请先打开代理或加速软件再重试。",
    "LOGIN_REQUIRED": "下载服务要求有效登录，请先在 Suno 官网确认已登录且这首歌可下载，再重试。",
    "DOWNLOAD_DENIED": "Suno 或文件服务拒绝了本次下载（403）。请在官网检查这首歌的下载权限和额度；此状态本身不能确认是额度用完。若官网可下载，请复制排障信息联系客服。",
    "DOWNLOAD_NOT_READY": "下载文件暂不可用或仍在准备（423），请稍后重试；持续出现时请在 Suno 官网确认歌曲状态。",
    "REMOTE_SERVICE_ERROR": "Suno 或文件服务暂时异常（5xx），请稍后重试，无需反复更换网络。",
    "REMOTE_REQUEST_REJECTED": "下载请求被服务端拒绝，请复制排障信息联系客服，不建议连续重试。",
    "NETWORK_TIMEOUT": "下载超时，请检查网络后重试。",
    "TASK_TIMEOUT": "本次下载等待过久，已停止，请检查网络后重试。",
    "TASK_REQUEST_LIMIT": "本次下载请求次数已达上限，已停止，请稍后重试。",
    "AUDIO_CANDIDATE_LIMIT": "未能在本次检查范围内找到可用音频，请确认歌曲链接后重试。",
    "NETWORK_BUSY": "上一次网络连接仍在结束，请稍后重试；无需反复点击下载。",
    "PROXY_CONFIGURATION_INVALID": "当前代理配置无法用于下载，请检查系统或环境代理设置。",
    "PROXY_UNSUPPORTED": "当前代理类型不受下载支持，请检查系统或环境代理设置。",
    "RATE_LIMITED": "请求过于频繁，请稍后再试。",
    "TIMEOUT": "下载超时，请检查网络后重试。",
    "SOURCE_TOO_LARGE": "歌曲文件超过 80 MB，暂不支持下载。",
    "TOO_LARGE": "歌曲文件超过 80 MB，暂不支持下载。",
    "TOO_LONG": "歌曲超过 12 分钟，暂不支持下载。",
    "INVALID_AUDIO": "未获取到可用的音频，请检查歌曲链接后重试。",
    "FFMPEG_MISSING": "缺少音频处理组件，请重新安装最新版风聆Studio。",
    "COMPONENT_MISSING": "缺少音频处理组件，请重新安装最新版风聆Studio。",
    "MP3_ENCODER_MISSING": "缺少 MP3 转换组件，请重新安装最新版风聆Studio，或先选择 WAV。",
    "CONVERSION_FAILED": "音频转换失败，请重新下载或选择另一种格式。",
    "CONVERSION_TIMEOUT": "音频处理超时，请稍后重试。",
    "OUTPUT_TOO_LARGE": "转换后的文件超过 250 MB，暂不支持保存。",
    "VERIFY_FAILED": "音频校验未通过，请重新下载。",
    "SAVE_FAILED": "文件保存失败，请检查目标文件夹权限和磁盘剩余空间，或改存本机“下载”文件夹。",
    "DIRECTORY_UNAVAILABLE": "保存文件夹不存在或外接硬盘未连接。请接好硬盘，或点击“选择保存文件夹”重新选择；不会改存其他位置。",
    "DIRECTORY_UNWRITABLE": "无法写入这个保存文件夹。请检查文件夹权限、硬盘连接和剩余空间，或重新选择文件夹；不会改存其他位置。",
    "DIRECTORY_SETTINGS_INVALID": "无法读取上次的保存位置。请重新选择保存文件夹，确认后再下载。",
    "DIRECTORY_SETTINGS_FAILED": "保存位置设置未能记住，原设置没有改变。请检查本机可用空间后重新选择。",
    "TEMP_FAILED": "无法创建下载临时文件，请检查磁盘剩余空间。",
    "CLEANUP_FAILED": "下载已停止，但临时文件清理失败，请重新打开软件后重试。",
    "CANCELLED": "已取消下载。",
    "STALE_JOB": "该下载任务已结束，请刷新后再试。",
    "ALREADY_SAVED": "文件已保存，正在完成收尾。",
    "DOWNLOAD_FAILED": "下载失败，请检查歌曲链接后重试。",
}


# Reasons come from suno_download._network_detail(). Windows only for now.
_NETWORK_DETAILS = {
    "proxy_failure": "NETWORK_PROXY_FAILED", "dns_failure": "NETWORK_DNS_FAILED",
    "tls_certificate": "NETWORK_CERTIFICATE_FAILED", "interrupted": "NETWORK_INTERRUPTED",
    "unreachable": "NETWORK_UNREACHABLE", "timeout": "NETWORK_TIMEOUT",
}


class _JobError(Exception):
    def __init__(self, code: str):
        self.code = code if code in _ERRORS else "DOWNLOAD_FAILED"
        super().__init__(_ERRORS[self.code])


def _directory_error(directory: Path, *, must_exist: bool, probe: bool = False) -> str:
    """Never recreate a user-selected folder or silently fall back elsewhere."""
    try:
        if not directory.is_absolute():
            return "DIRECTORY_UNAVAILABLE"
        directory = compat.windows_io_path(directory, reserve=64)
        if not directory.exists():
            if must_exist:
                return "DIRECTORY_UNAVAILABLE"
            if not probe:
                return ""
            directory.mkdir(parents=True, exist_ok=True)
        if not directory.is_dir():
            return "DIRECTORY_UNAVAILABLE"
        if not os.access(directory, os.W_OK | os.X_OK):
            return "DIRECTORY_UNWRITABLE"
        if probe:
            fd, name = tempfile.mkstemp(prefix=".fengling-write-check-", dir=directory)
            try:
                os.close(fd)
            finally:
                Path(name).unlink()
        return ""
    except (OSError, ValueError):
        return "DIRECTORY_UNWRITABLE"


def _public_error(code) -> str:
    """Translate only recognized codes; never pass arbitrary resolver messages."""
    if not isinstance(code, str):
        return "DOWNLOAD_FAILED"
    if code in _ERRORS:
        return code
    aliases = {
        "INVALID_SUNO_URL": "INVALID_URL", "UNSUPPORTED_SUNO_LINK": "UNSUPPORTED_URL",
        "SONG_ID_MISMATCH": "INVALID_AUDIO", "REQUEST_TIMEOUT": "NETWORK_TIMEOUT",
        "AUDIO_NOT_FOUND": "UNAVAILABLE", "AUDIO_TOO_LONG": "TOO_LONG",
        "AUDIO_TOO_LARGE": "SOURCE_TOO_LARGE", "CRYPTO_UNAVAILABLE": "COMPONENT_MISSING",
    }
    if code in aliases:
        return aliases[code]
    if code in {"AUDIO_CONTAINER_INCOMPLETE", "AUDIO_METADATA_INVALID",
                "AUDIO_CONTAINER_UNSUPPORTED", "DECRYPTED_AUDIO_INVALID"}:
        return "INVALID_AUDIO"
    if code in {"RIGHTS_RESPONSE_INVALID", "RIGHTS_MISSING", "LICENSE_BASE64_INVALID",
                "DOWNLOAD_LICENSE_MISSING", "DOWNLOAD_LICENSE_INVALID", "DOWNLOAD_LICENSE_UNWRAP_FAILED"}:
        return "UNAVAILABLE"
    match = re.fullmatch(r"(PAGE|AUDIO|RIGHTS)_HTTP_(\d{3})", code)
    if match:
        status = int(match[2])
        if status == 429:
            return "RATE_LIMITED"
        if status == 404:
            return "NOT_FOUND"
        if status == 401:
            return "LOGIN_REQUIRED"
        if status == 403:
            return "DOWNLOAD_DENIED"
        if status == 423:
            return "DOWNLOAD_NOT_READY"
        if status in {408, 504}:
            return "NETWORK_TIMEOUT"
        if 500 <= status <= 599:
            return "REMOTE_SERVICE_ERROR"
        return "REMOTE_REQUEST_REJECTED"
    match = re.fullmatch(r"(PAGE|AUDIO|RIGHTS)_(REDIRECT_NOT_ALLOWED|REDIRECT_POLICY_VIOLATION|"
                         r"URL_NOT_ALLOWED|LENGTH_INVALID|LENGTH_MISMATCH|TOO_LARGE|EMPTY|"
                         r"IDLE_TIMEOUT|CONTENT_ENCODING_INVALID|CONTENT_TYPE_INVALID)", code)
    if match:
        suffix = match[2]
        if suffix == "IDLE_TIMEOUT":
            return "NETWORK_TIMEOUT"
        if suffix in {"REDIRECT_NOT_ALLOWED", "REDIRECT_POLICY_VIOLATION", "URL_NOT_ALLOWED"}:
            return "UNSAFE_URL"
        if suffix == "TOO_LARGE" and match[1] == "AUDIO":
            return "SOURCE_TOO_LARGE"
        return "INVALID_AUDIO"
    return "DOWNLOAD_FAILED"


def _default_downloader(source_url, **kwargs):
    # Both package imports in tests and the desktop's engine sys.path work.
    try:
        from .suno_download import download
    except ImportError:
        from suno_download import download
    return download(source_url, **kwargs)


def download_support_event(code, phase="", http_status=None, *, support_id="", occurred_at="") -> dict:
    """Construct diagnostics exclusively from enums, never resolver text/URLs."""
    code = _public_error(code)
    phases = {"authorizing": "校验软件授权", "starting": "启动下载",
              "queued": "等待下载空位", "resolving": "解析歌曲", "downloading": "下载音频", "converting": "转换音频",
              "waiting_conversion": "等待音频处理", "encoding": "生成 MP3", "verifying": "校验音频", "saving": "保存文件",
              "cancelling": "取消与清理"}
    phase = phase if isinstance(phase, str) and phase in phases else "resolving"
    http_status = http_status if isinstance(http_status, int) and not isinstance(http_status, bool) and 100 <= http_status <= 599 else None
    category = {401: "authentication_required", 403: "access_denied", 409: "conflict",
                404: "not_found", 429: "rate_limited"}.get(http_status, "http_error" if http_status else "unknown")
    actions = ["检查歌曲链接和网络后重试", "仍失败时复制排障信息给智能客服"]
    if code == "LICENSE_REQUIRED":
        category = "local_authorization_rejected"
        actions = ["检查风聆Studio 激活状态后重试", "仍失败时复制排障信息给智能客服"]
    elif code == "LICENSE_SERVICE_UNREACHABLE":
        category = "authorization_service_unreachable"
        actions = ["检查网络、VPN 或代理后重试，不需要更换卡密", "仍失败时复制排障信息给智能客服"]
    elif code == "LICENSE_SERVICE_ERROR":
        category = "authorization_service_error"
        actions = ["稍等一会儿后重试，不需要更换卡密", "仍失败时复制排障信息给智能客服"]
    elif code == "MACHINE_ID_UNAVAILABLE":
        category = "machine_identity_unavailable"
        actions = ["稍等几秒后重试，不需要更换卡密", "仍失败时复制排障信息给智能客服"]
    elif code == "CANCELLED":
        actions = ["需要时重新开始下载"]
    elif code == "LOGIN_REQUIRED":
        actions = ["在 Suno 官网确认账号已登录及歌曲是否可下载", "仍失败时复制排障信息给智能客服"]
    elif code == "REMOTE_SERVICE_ERROR":
        actions = ["服务端暂时异常，请稍后重试", "无需反复切换网络或重新安装软件"]
    elif code == "DOWNLOAD_NOT_READY":
        actions = ["请稍后重试，并在 Suno 官网确认歌曲状态", "持续出现时复制排障信息给智能客服"]
    elif http_status == 403:
        actions = ["平台拒绝本次访问，具体原因和恢复时间尚未确认", "确认歌曲可用；不要反复重试"]
    elif http_status == 429 or code == "RATE_LIMITED":
        actions = ["平台暂时限制请求，恢复时间尚未确认，请勿反复重试"]
    elif code in {"SAVE_FAILED", "TEMP_FAILED", "CLEANUP_FAILED"}:
        actions = ["检查目标文件夹权限和磁盘剩余空间", "仍失败时复制排障信息给智能客服"]
    elif code.startswith("DIRECTORY_"):
        category = "local_save_directory"
        actions = ["检查保存文件夹及外接硬盘是否可用", "点击“选择保存文件夹”重新选择后再下载"]
    elif code in {"CONVERSION_FAILED", "VERIFY_FAILED", "CONVERSION_TIMEOUT"}:
        actions = ["重新下载或选择另一种格式", "仍失败时复制排障信息给智能客服"]
    elif code in {"PROXY_CONFIGURATION_INVALID", "PROXY_UNSUPPORTED"}:
        actions = ["检查系统或环境代理设置；软件不会自动修改网络配置"]
    elif code == "NETWORK_PROXY_FAILED":
        actions = ["确认代理或加速软件正在运行，换一个节点后重试", "仍失败时点“一键自检并复制”发给智能客服"]
    elif code == "NETWORK_CERTIFICATE_FAILED":
        actions = ["把电脑日期和时间改成自动同步后重试", "仍失败时换一个代理节点，再把自检结果发给智能客服"]
    elif code in {"NETWORK_DNS_FAILED", "NETWORK_INTERRUPTED", "NETWORK_UNREACHABLE"}:
        actions = ["检查网络或换一个代理节点后重试", "仍失败时点“一键自检并复制”发给智能客服"]
    elif code == "NETWORK_BUSY":
        actions = ["等待上次网络工作结束后重试，不要反复点击"]
    return {
        "source": "download", "status": "cancelled" if code == "CANCELLED" else "failed",
        "time": occurred_at if isinstance(occurred_at, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", occurred_at) else time.strftime("%Y-%m-%d %H:%M:%S"),
        "supportId": support_id if isinstance(support_id, str) and re.fullmatch(r"DL-\d{8}-[A-F0-9]{6}", support_id) else "DL-" + time.strftime("%m%d%H%M") + "-" + uuid.uuid4().hex[:6].upper(),
        "errorCode": code, "phase": phase, "stage": "Suno 下载 / " + phases[phase],
        "message": _ERRORS[code], "actions": actions,
        "retryable": http_status not in {401, 403} and code not in {"FFMPEG_MISSING", "COMPONENT_MISSING", "MP3_ENCODER_MISSING"},
        "httpStatus": http_status, "httpCategory": category,
        "httpSource": "local_api" if phase in {"authorizing", "starting"} else "remote_download" if http_status else "unknown",
        "resolved": False,
    }


def _safe_title(value) -> str:
    value = unicodedata.normalize("NFKC", value if isinstance(value, str) else "")
    value = "".join(ch for ch in value if unicodedata.category(ch) not in {"Cc", "Cf", "Cs"})
    value = re.sub(r'[<>:"/\\|?*]', "_", value)
    value = re.sub(r"\s+", " ", value).strip(" .")
    # Leave room for extension, a collision suffix, and common filesystem limits.
    value = value[:80]
    while len(value.encode("utf-8")) > 180:
        value = value[:-1]
    if not value or value.upper().split(".")[0] in {
        "CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }:
        return "Suno歌曲"
    return value


class DownloadManager:
    """Own exactly one job until its subprocess and temporary files are gone."""

    def __init__(self, work_root: Path, output_dir: Path, ffmpeg: Callable[[], Path],
                 downloader: Callable | None = None, event_callback: Callable | None = None,
                 *, require_existing_output: bool = False, completion_callback: Callable | None = None):
        self._work_root = Path(work_root).expanduser().absolute()
        self._output_dir = Path(output_dir).expanduser().absolute()
        self._require_existing_output = require_existing_output
        self._ffmpeg = ffmpeg
        self._downloader = downloader or _default_downloader
        self._event_callback = event_callback
        self._completion_callback = completion_callback
        self._lock = threading.RLock()
        self._cancel = threading.Event()
        self._thread: threading.Thread | None = None
        self._process: subprocess.Popen | None = None
        self._closed = False
        self._published = False
        self._state = self._empty_state()

    def _empty_state(self) -> dict:
        return {"ok": True, "jobId": "", "status": "idle", "running": False,
                "phase": "idle", "message": "粘贴 Suno 歌曲链接即可下载。",
                "title": "", "format": "mp3", "receivedBytes": 0,
                "totalBytes": None, "progress": None, "indeterminate": True,
                "filename": "", "outputDirectory": str(self._output_dir),
                "errorCode": "", "warningCode": "", "warningMessage": "", "supportId": "", "supportEvent": {}}

    def _record_event(self, code, phase, http_status=None):
        event = download_support_event(code, phase, http_status)
        self._state.update(supportId=event["supportId"], supportEvent=event)
        if self._event_callback:
            try:
                self._event_callback(dict(event))
            except Exception:
                pass  # The safe event remains available in the job snapshot.

    def snapshot(self) -> dict:
        with self._lock:
            return dict(self._state)

    def _notify_completion(self, state):
        if self._completion_callback:
            try:
                self._completion_callback(state["status"])
            except Exception:
                pass

    def _rejected(self, code: str) -> dict:
        # Do not replace the running job's state with a stale command's error.
        return {**self._state, "ok": False, "errorCode": code, "message": _ERRORS[code]}

    def record_start_failure(self, code: str, *, http_status: int) -> dict:
        """The backend calls this while it still owns the start reservation."""
        with self._lock:
            if self._state["running"]:
                return self._rejected("BUSY")
            license_codes = {"LICENSE_REQUIRED", "LICENSE_SERVICE_UNREACHABLE", "LICENSE_SERVICE_ERROR",
                             "MACHINE_ID_UNAVAILABLE"}
            code = code if code in license_codes | {"DOWNLOAD_UNAVAILABLE"} else "DOWNLOAD_UNAVAILABLE"
            self._state = {**self._empty_state(), "status": "failed", "phase": "failed",
                           "errorCode": code, "message": _ERRORS[code], "failedBeforeStart": True}
            self._record_event(code, "authorizing" if code in license_codes else "starting", http_status)
            return {**self._state, "ok": False}

    def start(self, url: str, format: str) -> dict:
        with self._lock:
            if self._closed:
                return self._rejected("CLOSED")
            if self._state["running"]:
                return self._rejected("BUSY")
            if not isinstance(format, str) or format not in {"mp3", "wav"}:
                return self._rejected("INVALID_FORMAT")
            job_id = uuid.uuid4().hex
            self._cancel = threading.Event()
            self._published = False
            self._state = {**self._empty_state(), "jobId": job_id, "running": True,
                           "status": "running", "phase": "resolving", "format": format,
                           "message": "正在解析歌曲链接…"}
            self._thread = threading.Thread(target=self._run,
                                            args=(job_id, url, format, self._cancel, self._output_dir),
                                            name=f"suno-download-{job_id[:8]}", daemon=False)
            try:
                self._thread.start()
            except Exception:
                self._state.update(status="failed", running=False, phase="failed",
                                   errorCode="DOWNLOAD_FAILED", message=_ERRORS["DOWNLOAD_FAILED"])
                self._record_event("DOWNLOAD_FAILED", "resolving")
                self._thread = None
                self._notify_completion(self._state)
                return self._rejected("DOWNLOAD_FAILED")
            return dict(self._state)

    def cancel(self, job_id: str) -> dict:
        with self._lock:
            if not job_id or job_id != self._state["jobId"] or not self._state["running"]:
                return self._rejected("STALE_JOB")
            if self._published:
                return self._rejected("ALREADY_SAVED")
            self._cancel.set()
            self._state.update(phase="cancelling", message="正在取消并清理临时文件…",
                               progress=None, indeterminate=True)
            return dict(self._state)

    def set_output_directory(self, path: Path) -> dict:
        """Only trusted native chooser IPC may provide this path, never webpage input."""
        with self._lock:
            if self._closed:
                return self._rejected("CLOSED")
            if self._state["running"]:
                return self._rejected("BUSY")
            try:
                directory = Path(path).expanduser()
                if not directory.is_absolute() or not directory.is_dir():
                    return self._rejected("SAVE_FAILED")
                code = _directory_error(directory, must_exist=True, probe=True)
                if code:
                    return self._rejected(code)
                self._output_dir = directory
                self._require_existing_output = True
                self._state["outputDirectory"] = str(directory)
                return dict(self._state)
            except (TypeError, ValueError, OSError):
                return self._rejected("SAVE_FAILED")

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            if not self._published:
                self._cancel.set()
            thread = self._thread
        # The downloader contract requires bounded network I/O and cooperation
        # with cancel_event. Joining also covers conversion and final cleanup.
        if thread is not None and thread is not threading.current_thread():
            thread.join()

    @staticmethod
    def _check_cancel(cancel_event: threading.Event) -> None:
        if cancel_event.is_set():
            raise _JobError("CANCELLED")

    def _update(self, job_id: str, **values) -> None:
        with self._lock:
            if self._state["jobId"] == job_id and not self._cancel.is_set():
                self._state.update(values)

    def _run(self, job_id: str, url: str, format: str,
             cancel_event: threading.Event, output_dir: Path) -> None:
        scratch: Path | None = None
        partial: Path | None = None
        saved: Path | None = None
        error_code = ""
        http_status = None

        def on_status(_message):
            # Resolver text is not a user-visible error channel: URLs and raw
            # transport exceptions must never reach the customer or logs.
            self._check_cancel(cancel_event)
            if _message == 'BATCH_WAITING':
                self._update(job_id, phase='queued', message='正在等待下载空位，请稍候…', progress=None, indeterminate=True)
            elif _message == 'BATCH_READY':
                self._update(job_id, phase='resolving', message='正在读取歌曲…', progress=None, indeterminate=True)

        def on_progress(received, total):
            self._check_cancel(cancel_event)
            if isinstance(received, bool) or not isinstance(received, int) or received < 0:
                return
            if received > MAX_SOURCE_BYTES:
                raise _JobError("SOURCE_TOO_LARGE")
            total = total if isinstance(total, int) and not isinstance(total, bool) and total > 0 else None
            if total is not None and total > MAX_SOURCE_BYTES:
                raise _JobError("SOURCE_TOO_LARGE")
            progress = min(99.0, round(received / total * 100, 1)) if total else None
            self._update(job_id, phase="downloading", message="正在下载歌曲…",
                         receivedBytes=received, totalBytes=total,
                         progress=progress, indeterminate=progress is None)

        try:
            self._check_cancel(cancel_event)
            result = self._downloader(url, cancel_event=cancel_event,
                                      on_status=on_status, on_progress=on_progress)
            self._check_cancel(cancel_event)
            if not isinstance(result, dict):
                raise _JobError("INVALID_AUDIO")
            audio = result.get("audio")
            if not isinstance(audio, bytes) or not audio:
                raise _JobError("INVALID_AUDIO")
            if len(audio) > MAX_SOURCE_BYTES:
                raise _JobError("SOURCE_TOO_LARGE")
            container = result.get("container")
            if container not in _DEMUXERS:
                raise _JobError("INVALID_AUDIO")
            info = result.get("media_info") or {}
            duration = info.get("durationSeconds") if isinstance(info, dict) else None
            if (isinstance(duration, bool) or not isinstance(duration, (int, float))
                    or not math.isfinite(duration) or duration <= 0):
                duration = None
            if duration and duration > MAX_DURATION_SECONDS:
                raise _JobError("TOO_LONG")
            title = _safe_title(result.get("title"))
            self._update(job_id, title=title, phase="converting", message="正在转换音频…",
                         receivedBytes=len(audio), progress=None, indeterminate=True)
            try:
                ffmpeg = Path(self._ffmpeg())
                if not ffmpeg.is_file() or not os.access(ffmpeg, os.X_OK):
                    raise _JobError("FFMPEG_MISSING")
            except Exception:
                raise _JobError("FFMPEG_MISSING") from None
            try:
                self._work_root.mkdir(parents=True, exist_ok=True)
                scratch = Path(tempfile.mkdtemp(prefix="suno-download-", dir=self._work_root))
                source = scratch / "source.audio"
                with source.open("xb") as stream:
                    stream.write(audio)
                del audio, result
            except OSError:
                raise _JobError("TEMP_FAILED") from None
            with self._conversion_slot(job_id, cancel_event):
                converted = self._convert_audio(ffmpeg, source, scratch, container, format,
                                                cancel_event, job_id, duration)
            self._check_cancel(cancel_event)
            self._update(job_id, phase="saving", message="正在保存文件…",
                         progress=None, indeterminate=True)
            try:
                code = _directory_error(output_dir, must_exist=self._require_existing_output, probe=True)
                if code:
                    raise _JobError(code)
                # A sanitized song title can still be longer than a temporary name.
                publish_dir = compat.windows_io_path(output_dir, reserve=len(title) * 2 + 24)
                fd, name = tempfile.mkstemp(prefix=".fengling-download-", suffix=".partial", dir=publish_dir)
                partial = Path(name)
                with os.fdopen(fd, "wb") as target, converted.open("rb") as source_stream:
                    while chunk := source_stream.read(COPY_CHUNK_BYTES):
                        self._check_cancel(cancel_event)
                        target.write(chunk)
                    target.flush()
                    os.fsync(target.fileno())
                for number in range(1, 10001):
                    filename = f"{title}{'' if number == 1 else f' ({number})'}.{format}"
                    candidate = publish_dir / filename
                    # Commit and cancellation have a single linearization point.
                    with self._lock:
                        self._check_cancel(cancel_event)
                        try:
                            publish_no_clobber(partial, candidate)
                        except FileExistsError:
                            continue
                        saved = candidate
                        self._published = True
                    break
                else:
                    raise _JobError("SAVE_FAILED")
            except OSError:
                raise _JobError("SAVE_FAILED") from None
        except BaseException as exc:
            # Never include str(exc), URLs, FFmpeg stderr, or exception reprs.
            raw_code = getattr(exc, "code", "DOWNLOAD_FAILED")
            error_code = _public_error(raw_code)
            if compat.IS_WINDOWS and raw_code == "NETWORK_ERROR":
                detail = getattr(exc, "network_detail", "")
                error_code = _NETWORK_DETAILS.get(detail, error_code) if isinstance(detail, str) else error_code
            match = re.fullmatch(r"(?:PAGE|AUDIO|RIGHTS)_HTTP_(\d{3})", raw_code) if isinstance(raw_code, str) else None
            http_status = int(match[1]) if match else None
            if cancel_event.is_set() and saved is None:
                error_code = "CANCELLED"
        finally:
            completed = None
            cleanup_failed = False
            if partial is not None:
                cleanup_failed = not self._cleanup_temporary(partial, directory=False)
            if scratch is not None:
                scratch_cleaned = self._cleanup_temporary(scratch, directory=True)
                cleanup_failed = cleanup_failed or not scratch_cleaned
            with self._lock:
                if self._state["jobId"] == job_id:
                    if saved is not None:
                        self._state.update(status="succeeded", phase="done", message="下载完成，文件已保存。",
                                           filename=saved.name, savedPath=str(saved), errorCode="",
                                           warningCode="CLEANUP_FAILED" if cleanup_failed else "",
                                           warningMessage=_SAVED_CLEANUP_WARNING if cleanup_failed else "",
                                           progress=100.0, indeterminate=False)
                        if self._event_callback:
                            try:
                                self._event_callback({"status": "succeeded"})
                            except Exception:
                                pass
                    else:
                        if cleanup_failed:
                            error_code = "CLEANUP_FAILED"
                        error_code = error_code or "DOWNLOAD_FAILED"
                        status = "cancelled" if error_code == "CANCELLED" else "failed"
                        self._record_event(error_code, self._state.get("phase"), http_status)
                        self._state.update(status=status, phase=status, message=_ERRORS[error_code],
                                           errorCode=error_code, progress=None, indeterminate=True)
                    self._state["running"] = False
                    completed = dict(self._state)
            # No callback may acquire the batch lock while holding a job lock.
            if completed is not None:
                self._notify_completion(completed)

    @contextmanager
    def _conversion_slot(self, job_id, cancel_event):
        self._update(job_id, phase="waiting_conversion", message="音频已下载，正在等待音频处理…",
                     progress=None, indeterminate=True)
        acquired = False
        try:
            while not acquired:
                self._check_cancel(cancel_event)
                acquired = _CONVERSION_SLOTS.acquire(timeout=0.05)
            self._check_cancel(cancel_event)
            self._update(job_id, phase="converting", message="正在转换音频…")
            yield
        finally:
            if acquired:
                _CONVERSION_SLOTS.release()

    def _convert_audio(self, ffmpeg, source, scratch, container, format,
                       cancel_event, job_id, duration):
        # The shared slot covers decoding, LAME encoding AND full verification.
        pcm = scratch / "converted.wav"
        args = self._input_args(ffmpeg, source, _DEMUXERS[container])
        args += ["-map", "0:a:0", "-vn", "-sn", "-dn", "-map_metadata", "-1",
                 "-ac", "2", "-ar", "48000", "-c:a", "pcm_s16le", "-f", "wav",
                 "-n", str(pcm)]
        self._run_ffmpeg(args, cancel_event, job_id, duration, pcm, "CONVERSION_FAILED")
        converted = pcm
        if format == "mp3":
            converted = scratch / "converted.mp3"
            self._update(job_id, phase="encoding", message="正在生成 MP3 文件…",
                         progress=None, indeterminate=True)
            self._encode_mp3(pcm, converted, cancel_event, job_id)
        self._check_cancel(cancel_event)
        self._update(job_id, phase="verifying", message="正在校验音频完整性…",
                     progress=None, indeterminate=True)
        verify = self._input_args(ffmpeg, converted, _DEMUXERS[format])
        verify += ["-map", "0:a:0", "-vn", "-sn", "-dn", "-f", "null", "-"]
        decoded_seconds = self._run_ffmpeg(verify, cancel_event, job_id, duration,
                                           converted, "VERIFY_FAILED")
        if decoded_seconds <= 0:
            raise _JobError("VERIFY_FAILED")
        return converted

    @staticmethod
    def _cleanup_temporary(path: Path, *, directory: bool) -> bool:
        # Only the exact mkstemp/mkdtemp paths owned by this job are supplied.
        # Retry once, without scanning siblings or deleting a parent directory.
        for _attempt in range(2):
            try:
                if directory:
                    shutil.rmtree(path)
                else:
                    path.unlink(missing_ok=True)
                return True
            except FileNotFoundError:
                # A missing child can abort rmtree while its root still exists.
                # Only consider the operation complete if our target is gone.
                try:
                    path.lstat()
                except FileNotFoundError:
                    return True
                except OSError:
                    pass
            except OSError:
                pass
        return False

    @staticmethod
    def _input_args(ffmpeg: Path, source: Path, demuxer: str) -> list[str]:
        # Forced, finite audio demuxers reject playlists even if their extension
        # or resolver metadata claims that they are audio. No network protocol
        # is permitted in input files or nested media references.
        return [str(ffmpeg), "-nostdin", "-hide_banner", "-loglevel", "error", "-xerror",
                "-progress", "pipe:1", "-nostats", "-protocol_whitelist", "file,pipe",
                "-format_whitelist", demuxer, "-f", demuxer, "-i", str(source)]

    def _encode_mp3(self, pcm: Path, output: Path, cancel_event: threading.Event, job_id: str) -> None:
        # The existing signed desktop FFmpeg decodes MP3 but has no MP3 encoder.
        # Keep that upload-compatible binary and use the bundled LAME binding.
        try:
            import lameenc
        except ImportError:
            raise _JobError("MP3_ENCODER_MISSING") from None
        deadline = time.monotonic() + FFMPEG_TIMEOUT_SECONDS
        try:
            encoder = lameenc.Encoder()
            encoder.set_bit_rate(192)
            encoder.set_in_sample_rate(48000)
            encoder.set_channels(2)
            encoder.set_quality(2)
            if hasattr(encoder, "silence"):
                encoder.silence()
            with wave.open(str(pcm), "rb") as source, output.open("xb") as target:
                if (source.getsampwidth(), source.getframerate(), source.getnchannels()) != (2, 48000, 2):
                    raise _JobError("CONVERSION_FAILED")
                frame_count = source.getnframes()
                if frame_count / 48000 > MAX_DURATION_SECONDS:
                    raise _JobError("TOO_LONG")
                frames_read = 0
                written = 0
                while data := source.readframes(16384):
                    self._check_cancel(cancel_event)
                    if time.monotonic() > deadline:
                        raise _JobError("CONVERSION_TIMEOUT")
                    encoded = encoder.encode(data)
                    written += len(encoded)
                    if written > MAX_OUTPUT_BYTES:
                        raise _JobError("OUTPUT_TOO_LARGE")
                    target.write(encoded)
                    frames_read += len(data) // 4
                    self._update(job_id, progress=min(99.0, round(frames_read / frame_count * 100, 1)),
                                 indeterminate=False)
                self._check_cancel(cancel_event)
                encoded = encoder.flush()
                if written + len(encoded) > MAX_OUTPUT_BYTES:
                    raise _JobError("OUTPUT_TOO_LARGE")
                target.write(encoded)
        except _JobError:
            raise
        except Exception:
            raise _JobError("CONVERSION_FAILED") from None

    @staticmethod
    def _stop_process(process: subprocess.Popen) -> None:
        if process.poll() is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                process.wait()
        else:
            process.wait()

    def _run_ffmpeg(self, args: list[str], cancel_event: threading.Event, job_id: str,
                    duration: float | None, output: Path, failure_code: str) -> float:
        self._check_cancel(cancel_event)
        process: subprocess.Popen | None = None
        selector = compat.pipe_selector()
        decoded_seconds = 0.0
        pending = b""
        deadline = time.monotonic() + FFMPEG_TIMEOUT_SECONDS
        try:
            try:
                process = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                           stderr=subprocess.DEVNULL, **compat.new_session_kwargs())
            except OSError:
                raise _JobError("FFMPEG_MISSING") from None
            with self._lock:
                self._process = process
            selector.register(process.stdout, selectors.EVENT_READ)
            while True:
                self._check_cancel(cancel_event)
                if time.monotonic() > deadline:
                    raise _JobError("CONVERSION_TIMEOUT")
                if output.exists() and output.stat().st_size > MAX_OUTPUT_BYTES:
                    raise _JobError("OUTPUT_TOO_LARGE")
                for key, _ in selector.select(timeout=0.05):
                    chunk = compat.read_selected(key, 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    pending += chunk
                    if len(pending) > 65536:
                        raise _JobError(failure_code)
                    while b"\n" in pending:
                        line, pending = pending.split(b"\n", 1)
                        if line.startswith(b"out_time_us="):
                            try:
                                elapsed = max(0.0, int(line.split(b"=", 1)[1]) / 1_000_000)
                            except ValueError:
                                continue
                            decoded_seconds = max(decoded_seconds, elapsed)
                            # MP3 adds encoder padding; the source-to-PCM pass
                            # enforces the actual duration at one-sample precision.
                            padding = 0.1 if failure_code == "VERIFY_FAILED" and output.suffix == ".mp3" else 1 / 48000
                            if decoded_seconds > MAX_DURATION_SECONDS + padding:
                                raise _JobError("TOO_LONG")
                            if duration:
                                self._update(job_id, progress=min(99.0, round(elapsed / duration * 100, 1)),
                                             indeterminate=False)
                if process.poll() is not None and not selector.get_map():
                    break
            if process.wait() != 0:
                raise _JobError(failure_code)
            if not output.is_file() or not 0 < output.stat().st_size <= MAX_OUTPUT_BYTES:
                raise _JobError("OUTPUT_TOO_LARGE" if output.exists() else failure_code)
            return decoded_seconds
        finally:
            selector.close()
            if process is not None:
                try:
                    self._stop_process(process)
                finally:
                    if process.stdout is not None:
                        process.stdout.close()
                    with self._lock:
                        if self._process is process:
                            self._process = None


class _BatchRateLimit:
    """Stop new requests after one 429; only an explicit later retry resets it."""

    def __init__(self):
        self._lock = threading.Lock()
        self._seen = False
        self._retry_at = 0.0

    def mark(self):
        with self._lock:
            if not self._seen:
                self._seen = True
                self._retry_at = time.monotonic() + LOCAL_RATE_LIMIT_COOLDOWN_SECONDS

    def check(self):
        with self._lock:
            if self._seen:
                raise _JobError("RATE_LIMITED")

    def snapshot(self):
        with self._lock:
            return self._seen, max(0, math.ceil(self._retry_at - time.monotonic()))


def _canonical_batch_url(value):
    try:
        from .suno_download import normalize_source_url
    except ImportError:
        from suno_download import normalize_source_url
    normalized = normalize_source_url(value)
    if not normalized:
        return ""
    parsed = urllib.parse.urlsplit(normalized)
    kind, song_id = parsed.path.strip("/").split("/")
    # Tracking parameters are not necessary to identify a song. Never retain
    # them (or any resolved audio/rights URL) in a customer-visible snapshot.
    return f"https://suno.com/{kind.lower()}/{song_id}"


class BatchDownloadManager:
    """A bounded group of independent jobs, using the proven single-job saver.

    No scheduler automatically replays errors. A 429 closes the group's next-
    request gate while already active requests may finish. The short local
    cooldown prevents repeated clicks; it does NOT predict platform recovery.
    """

    def __init__(self, work_root: Path, output_dir: Path, ffmpeg: Callable[[], Path],
                 downloader: Callable | None = None, event_callback: Callable | None = None,
                 *, preferences_path: Path | None = None, recovery_path: Path | None = None):
        self._work_root = Path(work_root)
        self._output_dir = Path(output_dir).expanduser().absolute()
        self._preferences_path = Path(preferences_path) if preferences_path is not None else None
        self._recovery = DownloadRecovery(recovery_path)
        self._custom_output = False
        self._settings_error = ""
        self._load_directory_preference()
        self._ffmpeg = ffmpeg
        self._downloader = downloader
        self._event_callback = event_callback
        self._lock = threading.RLock()
        self._closed = False
        self._batch_id = ""
        self._batch_mode = False
        self._format = "mp3"
        self._entries = []
        self._rate_limit = _BatchRateLimit()
        self._download_slots = threading.BoundedSemaphore(MAX_DOWNLOAD_WORKERS)
        self._start_failure = {}
        # This control object never launches jobs or performs network requests.
        self._control = DownloadManager(work_root, self._output_dir, ffmpeg,
                                        require_existing_output=self._custom_output)

    def _load_directory_preference(self):
        path = self._preferences_path
        if path is None:
            return
        try:
            with path.open("r", encoding="utf-8") as stream:
                raw = stream.read(16385)
            if len(raw) > 16384:
                raise ValueError()
            value = json.loads(raw)
            directory = value.get("outputDirectory") if isinstance(value, dict) else None
            if (value.get("version") != 1 or not isinstance(directory, str)
                    or not directory or len(directory) > 4096 or "\0" in directory
                    or not Path(directory).is_absolute()):
                raise ValueError()
            self._output_dir = Path(directory)
            self._custom_output = True
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, AttributeError):
            self._settings_error = "DIRECTORY_SETTINGS_INVALID"

    def _persist_directory(self, directory):
        path = self._preferences_path
        if path is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=".download-settings-", dir=path.parent)
        temporary = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump({"version": 1, "outputDirectory": str(directory)}, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    def _directory_problem(self, *, probe=False):
        return self._settings_error or _directory_error(
            self._output_dir, must_exist=self._custom_output, probe=probe)

    def _reject_directory(self, code):
        event = download_support_event(code, "saving")
        self._start_failure = {"errorCode": code, "message": _ERRORS[code],
                               "supportId": event["supportId"], "supportEvent": event,
                               "failedBeforeStart": True}
        if self._event_callback:
            try:
                self._event_callback(dict(event))
            except Exception:
                pass
        return self._rejected(code)

    def snapshot(self) -> dict:
        with self._lock:
            rows = [{**entry["manager"].snapshot(), "itemId": entry["itemId"],
                     "url": entry["url"], "attempt": entry["attempt"]}
                    for entry in self._entries]
            counts = {"total": len(rows), **{status: sum(row["status"] == status for row in rows)
                      for status in ("succeeded", "failed", "cancelled")},
                      "running": sum(bool(row["running"]) for row in rows)}
            if len(rows) == 1:
                state = {key: value for key, value in rows[0].items()
                         if key not in {"itemId", "url", "attempt"}}
            elif not rows:
                state = self._control.snapshot()
            else:
                terminal = counts["total"] - counts["running"]
                if counts["running"]:
                    status, phase = "running", "batch"
                    message = f"正在处理 {counts['running']} 首歌曲，已保存 {counts['succeeded']} 首。"
                elif counts["succeeded"] == counts["total"]:
                    status, phase = "succeeded", "done"
                    message = f"全部下载完成，已保存 {counts['succeeded']} 首歌曲。"
                elif counts["succeeded"]:
                    status, phase = "partial", "done"
                    message = f"已保存 {counts['succeeded']} 首，失败 {counts['failed']} 首，取消 {counts['cancelled']} 首。"
                elif counts["failed"]:
                    status, phase, message = "failed", "failed", "本批下载未保存歌曲，请查看每首歌曲的提示。"
                else:
                    status, phase, message = "cancelled", "cancelled", "已取消全部下载。"
                failed = next((row for row in rows if row["status"] == "failed"), {})
                state = {**self._control._empty_state(), "jobId": self._batch_id,
                         "status": status, "phase": phase, "running": bool(counts["running"]),
                         "format": self._format, "message": message,
                         "progress": round(terminal / len(rows) * 100, 1), "indeterminate": False,
                         "receivedBytes": sum(row.get("receivedBytes", 0) for row in rows),
                         "errorCode": failed.get("errorCode", ""),
                         "supportId": failed.get("supportId", ""),
                         "supportEvent": failed.get("supportEvent", {})}
            limited, remaining = self._rate_limit.snapshot()
            state.update(self._start_failure)
            directory_error = self._directory_problem()
            return copy.deepcopy({**state, "ok": True, "batchId": self._batch_id,
                                  "batchMode": self._batch_mode, "jobs": rows, "counts": counts,
                                  "outputDirectory": str(self._output_dir),
                                  "directoryRemembered": self._custom_output and self._preferences_path is not None,
                                  "directoryError": directory_error,
                                  "directoryMessage": _ERRORS.get(directory_error, ""),
                                  "recoveryNotice": self._recovery.notice(),
                                  "rateLimited": limited, "retryCooldownSeconds": remaining})

    def _rejected(self, code):
        return {**self.snapshot(), "ok": False, "errorCode": code, "message": _ERRORS[code]}

    def _can_start(self):
        if self._closed:
            return "CLOSED"
        if any(entry["manager"].snapshot()["running"] for entry in self._entries):
            return "BUSY"
        if self._rate_limit.snapshot()[1] > 0:
            return "RATE_LIMITED"
        return ""

    def _new_manager(self, rate_limit, item_id=""):
        batch_id = self._batch_id
        def downloader(url, **kwargs):
            cancel = kwargs["cancel_event"]
            acquired = False
            try:
                kwargs["on_status"]("BATCH_WAITING")
                while not acquired:
                    DownloadManager._check_cancel(cancel)
                    rate_limit.check()
                    acquired = self._download_slots.acquire(timeout=0.1)
                DownloadManager._check_cancel(cancel)
                rate_limit.check()
                kwargs["on_status"]("BATCH_READY")
                if self._downloader is None:
                    return _default_downloader(url, request_guard=rate_limit, **kwargs)
                return self._downloader(url, **kwargs)
            except Exception as exc:
                if _public_error(getattr(exc, "code", "")) == "RATE_LIMITED":
                    rate_limit.mark()
                raise
            finally:
                if acquired:
                    self._download_slots.release()

        def event_callback(event):
            # A successful sibling must not resolve another song's failure.
            # The web backend resolves a batch only from its complete snapshot.
            if self._event_callback and (not self._batch_mode or event.get("status") != "succeeded"):
                self._event_callback(event)

        return DownloadManager(self._work_root, self._output_dir, self._ffmpeg,
                               downloader=downloader, event_callback=event_callback,
                               require_existing_output=self._custom_output,
                               completion_callback=lambda status: self._recovery.update(batch_id, item_id, status))

    def start(self, url: str, format: str) -> dict:
        return self._start([url], format, batch_mode=False)

    def start_batch(self, urls, format: str) -> dict:
        return self._start(urls, format, batch_mode=True)

    def _start(self, urls, format, *, batch_mode):
        with self._lock:
            code = self._can_start()
            if code:
                return self._rejected(code)
            if not isinstance(format, str) or format not in {"mp3", "wav"}:
                return self._rejected("INVALID_FORMAT")
            if not isinstance(urls, (list, tuple)) or not 1 <= len(urls) <= MAX_BATCH_SIZE:
                return self._rejected("INVALID_BATCH")
            normalized = [_canonical_batch_url(value) for value in urls]
            if not all(normalized):
                return self._rejected("INVALID_URL")
            if len(set(normalized)) != len(normalized):
                return self._rejected("DUPLICATE_URL")
            code = self._directory_problem(probe=True)
            if code:
                return self._reject_directory(code)
            for entry in self._entries:
                entry["manager"].shutdown()
            self._batch_id = uuid.uuid4().hex
            self._batch_mode = batch_mode
            self._format = format
            self._rate_limit = _BatchRateLimit()
            self._start_failure = {}
            self._entries = []
            for url in normalized:
                item_id = uuid.uuid4().hex
                self._entries.append({"itemId": item_id, "url": url, "attempt": 1,
                                      "manager": self._new_manager(self._rate_limit, item_id)})
            self._recovery.begin(self._batch_id, [entry["itemId"] for entry in self._entries])
            for entry in self._entries:
                entry["manager"].start(entry["url"], format)
            return self.snapshot()

    def retry_failed(self) -> dict:
        with self._lock:
            code = self._can_start()
            if code:
                return self._rejected(code)
            failed = [entry for entry in self._entries if entry["manager"].snapshot()["status"] == "failed"]
            if not failed:
                return self._rejected("NO_FAILED_JOBS")
            code = self._directory_problem(probe=True)
            if code:
                return self._reject_directory(code)
            self._rate_limit = _BatchRateLimit()
            self._start_failure = {}
            for entry in failed:
                entry["manager"].shutdown()
                entry["manager"] = self._new_manager(self._rate_limit, entry["itemId"])
                entry["attempt"] += 1
                self._recovery.update(self._batch_id, entry["itemId"], "unconfirmed")
            for entry in failed:
                entry["manager"].start(entry["url"], self._format)
            return self.snapshot()

    def cancel(self, job_id: str) -> dict:
        with self._lock:
            for entry in self._entries:
                if entry["manager"].snapshot()["jobId"] == job_id:
                    response = entry["manager"].cancel(job_id)
                    return self.snapshot() if response["ok"] else self._rejected(response["errorCode"])
            return self._rejected("STALE_JOB")

    def cancel_all(self) -> dict:
        with self._lock:
            active = [(entry["manager"], entry["manager"].snapshot()) for entry in self._entries]
            if not any(state["running"] for _manager, state in active):
                return self._rejected("STALE_JOB")
            for manager, state in active:
                if state["running"]:
                    manager.cancel(state["jobId"])
            return self.snapshot()

    def record_start_failure(self, code: str, *, http_status: int) -> dict:
        with self._lock:
            if self._closed:
                return self._rejected("CLOSED")
            if any(entry["manager"].snapshot()["running"] for entry in self._entries):
                return self._rejected("BUSY")
            response = self._control.record_start_failure(code, http_status=http_status)
            self._start_failure = {key: response[key] for key in
                                   ("errorCode", "message", "supportId", "supportEvent", "failedBeforeStart")}
            if self._event_callback:
                try:
                    self._event_callback(copy.deepcopy(response["supportEvent"]))
                except Exception:
                    pass
            return {**self.snapshot(), "ok": False}

    def set_output_directory(self, path: Path) -> dict:
        with self._lock:
            if self._closed:
                return self._rejected("CLOSED")
            if any(entry["manager"].snapshot()["running"] for entry in self._entries):
                return self._rejected("BUSY")
            try:
                directory = Path(path).expanduser()
                code = _directory_error(directory, must_exist=True, probe=True)
                if code:
                    return self._rejected(code)
                self._persist_directory(directory)
            except (OSError, ValueError, TypeError):
                return self._rejected("DIRECTORY_SETTINGS_FAILED")
            self._output_dir = directory
            self._custom_output = True
            self._settings_error = ""
            self._control._output_dir = directory
            self._control._require_existing_output = True
            self._control._state["outputDirectory"] = str(directory)
            # Past successful rows keep their original saved paths. Only future
            # jobs/retries use the newly selected common destination.
            if self._start_failure.get("errorCode", "").startswith("DIRECTORY_"):
                self._start_failure = {}
            return self.snapshot()

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            managers = [entry["manager"] for entry in self._entries]
            # Signal every worker BEFORE joining any of them. No sibling can
            # start another request while shutdown waits for a slow first job.
            for manager in managers:
                state = manager.snapshot()
                if state["running"]:
                    manager.cancel(state["jobId"])
        for manager in managers:
            manager.shutdown()
        self._control.shutdown()
