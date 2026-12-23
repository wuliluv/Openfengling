"""Completed official stem results, isolated from paid submission and accounts.

Nothing is loaded implicitly. A trusted caller must provide an authorized ZIP
and a verified role mapping. No customer media, tokens or sample are bundled.
"""
from dataclasses import dataclass
import errno
import functools
import hashlib
import os
import platform_compat as compat
from pathlib import Path
import re
import secrets
import shutil
import stat
import tempfile
import threading
import zipfile
from urllib.parse import quote

from stem_separation import export_pair
from suno_download_jobs import publish_no_clobber


@dataclass(frozen=True)
class Artifact:
    path: Path
    name: str
    mime: str
    sha256: str


# Windows export diagnostics. Each thread remembers its latest export step so a
# failure is logged as one fixed-format line: codes, stage and reason only,
# never paths or file names. Nothing is written on Mac.
_export_trace = threading.local()
_diagnostic_sink = None
_IDENTITY_FIELDS = ("device", "inode", "size", "mtime", "changeTime")


def set_diagnostic_sink(writer):
    global _diagnostic_sink
    _diagnostic_sink = writer


def trace_export(stage, reason=None, winerror=None):
    _export_trace.stage, _export_trace.reason, _export_trace.winerror = stage, reason, winerror


def export_failure_line(route, error):
    code = error if isinstance(error, str) else getattr(error, "code", None)
    if not isinstance(code, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,39}", code):
        code = type(error).__name__ if isinstance(error, BaseException) else "UNKNOWN"
    winerror = getattr(error, "winerror", None)
    if not isinstance(winerror, int):
        winerror = getattr(_export_trace, "winerror", None)
    return "[stem-export] path=%s code=%s winerror=%s stage=%s reason=%s" % (
        route, code, winerror if isinstance(winerror, int) else "-",
        getattr(_export_trace, "stage", None) or "-", getattr(_export_trace, "reason", None) or "-")


def diagnostic(line):
    """Windows only; observability must never change an export result."""
    if not compat.IS_WINDOWS or _diagnostic_sink is None:
        return
    try:
        _diagnostic_sink(line)
    except Exception:
        pass


def log_export_failure(route, error):
    diagnostic(export_failure_line(route, error))


class _VerificationFailed(ValueError):
    """Same ValueError contract and message; adds a fixed diagnostic reason."""
    def __init__(self, message, reason, metadata_only=False):
        super().__init__(message)
        self.reason = reason
        self.metadata_only = metadata_only


def _identity_change(before, current):
    field = next((i for i, (old, new) in enumerate(zip(before, current)) if old != new), None)
    if field is None:
        return _VerificationFailed("本地文件在校验期间发生变化。", "symlink")
    # Same file at the same size; only mtime/ChangeTime moved (scanner tag,
    # attribute flip). Never accepted without a fresh full hash, see below.
    return _VerificationFailed("本地文件在校验期间发生变化。", "identity:" + _IDENTITY_FIELDS[field],
                               metadata_only=before[:3] == current[:3])


class StemWorkspace:
    def __init__(self, archive, destination, *, ffmpeg, duration, members):
        self.duration = duration
        self.artifacts = {}
        self._verified_files = {}
        destination = Path(destination)
        destination.mkdir(parents=True, exist_ok=True)
        for fmt in ("mp3", "wav"):
            rows = export_pair(archive, destination, ffmpeg=ffmpeg, duration=duration,
                               members=members, format=fmt)
            for row in rows:
                name = ("伴奏-去主唱" if row["role"] == "remove" else "人声-主唱") + "." + fmt
                self.artifacts[row["role"] + "-" + fmt] = Artifact(
                    Path(row["path"]), name, "audio/mpeg" if fmt == "mp3" else "audio/wav", row["sha256"])
            bundle = destination / ("pair-" + secrets.token_hex(8) + ".zip")
            with zipfile.ZipFile(bundle, "x", compression=zipfile.ZIP_STORED) as zf:
                for role in ("remove", "extract"):
                    item = self.artifacts[role + "-" + fmt]
                    zf.write(item.path, item.name)
            with bundle.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            self.artifacts["pair-" + fmt] = Artifact(bundle, "人声与伴奏-" + fmt.upper() + ".zip", "application/zip", digest)

    def snapshot(self):
        return {"ok": True, "state": "ready", "duration": self.duration,
                "formats": ["mp3", "wav"], "source": "official-completed-result",
                "canSubmit": False,
                "message": "已载入 Suno 官方完成的分离结果，试听和下载不会再次消耗积分。"}

    def can_save(self, kind, fmt):
        return fmt in {"mp3", "wav"} and kind + "-" + fmt in self.artifacts

    def prepare_export(self, kind, fmt):
        """Prepare a safe, immutable artifact key without choosing a destination.

        Legacy archive previews already contain their exports. Receipt-backed
        workspaces override this method to generate missing formats on demand.
        """
        if not self.can_save(kind, fmt):
            raise ValueError("请选择有效的音轨和格式。")
        if not self._verify_artifact(self.artifacts[kind + "-" + fmt]):
            raise ValueError("本地导出文件未通过校验，请重新准备结果；不会重新分离。")
        return kind + "-" + fmt

    def release_prepared(self, key):
        """Persistent audio/full bundles are not ephemeral export leases."""
        return None

    def prepared_export_valid(self, key):
        """Cheap advisory status only; actual readers always verify full bytes."""
        item = self.artifacts.get(key)
        if item is None:
            return False
        expected = getattr(self, "_verified_files", {}).get((item.path, item.sha256))
        if expected is None:
            return False
        try:
            info = item.path.lstat()
            if not stat.S_ISREG(info.st_mode):
                return False
            current = self._artifact_identity(info, path=item.path)
        except OSError:
            # Windows: the path re-open raced a metadata touch; decide by full bytes.
            return compat.IS_WINDOWS and self._verify_artifact(item)
        if current == expected:
            return True
        # Windows: a scanner/backup tag changed only ChangeTime/mtime of the same
        # file. Accept (and re-register) only when the full sha256 still matches.
        return compat.IS_WINDOWS and expected[:3] == current[:3] and self._verify_artifact(item)

    def _verify_artifact(self, item):
        """Full verification for preparation workers, never for status polling."""
        try:
            with self._open_verified_artifact(item):
                return True
        except (OSError, ValueError):
            return False

    @staticmethod
    def _artifact_identity(info, *, fd=None, path=None):
        stamp = compat.file_change_time(info, fd=fd, path=path)
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, stamp)

    def _open_verified_artifact(self, item):
        """Validate identity and digest on the same descriptor used by readers."""
        attempts = 3 if compat.IS_WINDOWS else 1
        # Only the final failure is traced: a retry that recovers must not be
        # named as the cause of a later, unrelated export failure.
        for attempt in range(attempts):
            try:
                return self._open_verified_once(item)
            except _VerificationFailed as error:
                # Windows only: metadata-only drift (same file, same size) is
                # retried with another complete hash on a stable identity.
                # Content changes fail the digest and are never retried.
                if not (error.metadata_only and attempt + 1 < attempts):
                    trace_export("verify", error.reason)
                    raise
            except OSError as error:
                # file_change_time(path=...) reports EAGAIN when the path re-open
                # raced a metadata change; Windows retries with a full re-hash.
                if not (compat.IS_WINDOWS and error.errno == errno.EAGAIN and attempt + 1 < attempts):
                    trace_export("verify", "open_failed", getattr(error, "winerror", None))
                    raise

    def _open_verified_once(self, item):
        descriptor = compat.os_open(item.path, os.O_RDONLY | compat.O_NOFOLLOW | compat.O_NONBLOCK)
        stream = os.fdopen(descriptor, "rb")
        try:
            before = os.fstat(stream.fileno())
            identity = self._artifact_identity
            before_identity = identity(before, fd=stream.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_size <= 0:
                raise _VerificationFailed("本地文件未通过完整性校验。", "not_regular")
            if hashlib.file_digest(stream, "sha256").hexdigest() != item.sha256:
                raise _VerificationFailed("本地文件未通过完整性校验。", "hash_mismatch")
            after = os.fstat(stream.fileno())
            current = identity(after, fd=stream.fileno())
            if current == before_identity:
                current = identity(item.path.lstat(), path=item.path)
            if current != before_identity or item.path.is_symlink():
                raise _identity_change(before_identity, current)
            if not hasattr(self, "_verified_files"):
                self._verified_files = {}
            self._verified_files[(item.path, item.sha256)] = before_identity
            stream.seek(0)
            return stream
        except BaseException:
            stream.close()
            raise

    def save(self, kind, fmt, directory):
        if not self.can_save(kind, fmt):
            raise ValueError("请选择有效的音轨和格式。")
        item = self.artifacts[kind + "-" + fmt]
        trace_export("save", "destination")
        directory = compat.windows_io_path(Path(directory), reserve=64).resolve(strict=True)
        directory = compat.windows_io_path(directory, reserve=64)
        if not directory.is_dir():
            raise ValueError("请选择一个可写入的文件夹。")
        # Copy into this filesystem, then publish complete bytes without ever
        # exposing a partial WAV/MP3/ZIP or overwriting existing music.
        name = Path(item.name)
        partial = None
        published = False
        cleanup_failed = False
        try:
            with self._open_verified_artifact(item) as source:
                trace_export("save", "copy")
                descriptor, filename = tempfile.mkstemp(prefix=".fengling-stems-", suffix=".partial", dir=directory)
                partial = Path(filename)
                with os.fdopen(descriptor, "wb") as output:
                    shutil.copyfileobj(source, output, length=1024 * 1024)
                    output.flush()
                    os.fsync(output.fileno())
            trace_export("save", "copy_hash")
            with partial.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != item.sha256:
                    raise ValueError("保存校验未通过，请重试。")
            trace_export("save", "publish")
            for _attempt in range(100):
                target = directory / (name.stem + "-" + secrets.token_hex(5) + name.suffix)
                try:
                    # Windows: retry a transient scanner/sync hold on the rename.
                    # FileExistsError is never retried, so nothing is overwritten.
                    compat.retry_sharing(functools.partial(publish_no_clobber, partial, target))
                except FileExistsError:
                    continue
                published = True
                break
            else:
                raise ValueError("无法为导出创建独立文件名，原文件未覆盖。")
        finally:
            if partial is not None:
                try:
                    compat.retry_sharing(functools.partial(partial.unlink, missing_ok=True))
                except OSError:
                    if not published:
                        raise
                    cleanup_failed = True
        message = "已保存并校验：" + compat.display_path(target)
        if cleanup_failed:
            message += "；临时文件未完全清理，已保存的文件不受影响。"
        return {"ok": True, "filename": target.name, "message": message,
                "warningCode": "CLEANUP_FAILED" if cleanup_failed else ""}

    def serve(self, handler, key, *, attachment, before_body=None):
        item = self.artifacts.get(key)
        if item is None or (not attachment and item.mime != "audio/mpeg"):
            handler.send_error(404)
            return
        try:
            stream = self._open_verified_artifact(item)
        except (OSError, ValueError):
            handler.send_error(410)
            return
        with stream:
            size = os.fstat(stream.fileno()).st_size
            start, end, partial = 0, size - 1, False
            value = handler.headers.get("Range")
            if value:
                match = re.fullmatch(r"bytes=(\d*)-(\d*)", value)
                if not match or not any(match.groups()):
                    handler.send_error(416)
                    return
                if not match[1]:
                    start = max(0, size - int(match[2]))
                else:
                    start = int(match[1])
                    end = min(int(match[2]), end) if match[2] else end
                if not 0 <= start <= end:
                    handler.send_error(416)
                    return
                partial = True
            handler.send_response(206 if partial else 200)
            handler.send_header("Content-Type", item.mime)
            handler.send_header("Content-Length", str(end - start + 1))
            handler.send_header("Accept-Ranges", "bytes")
            handler.send_header("Cache-Control", "no-store")
            handler.send_header("X-Content-Type-Options", "nosniff")
            handler.send_header("Referrer-Policy", "no-referrer")
            if attachment:
                suffix = Path(item.name).suffix
                handler.send_header("Content-Disposition", f'attachment; filename="fengling-stems{suffix}"; filename*=UTF-8\'\'{quote(item.name)}')
            if partial:
                handler.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            if compat.IS_WINDOWS:
                # Once the 206/200 header is out, any socket error means the
                # client went away (WinError 10053/10054) or stopped reading past
                # the socket timeout. Never append a JSON error to a started body.
                try:
                    handler.end_headers()
                    if before_body is not None:
                        before_body()
                    self._send_range(handler, stream, start, end)
                except OSError:
                    handler.close_connection = True
                return
            handler.end_headers()
            if before_body is not None:
                before_body()
            try:
                self._send_range(handler, stream, start, end)
            except (BrokenPipeError, ConnectionResetError):
                pass  # User stopped playback or cancelled a download.

    @staticmethod
    def _send_range(handler, stream, start, end):
        stream.seek(start)
        remaining = end - start + 1
        while remaining:
            chunk = stream.read(min(1024 * 1024, remaining))
            if not chunk:
                break
            handler.wfile.write(chunk)
            remaining -= len(chunk)
