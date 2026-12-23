"""Application-owned stem sessions and bounded, read-only export preparation."""
import hashlib
import json
import os
import platform_compat as compat
from collections import OrderedDict
from pathlib import Path
import re
import secrets
import stat
import threading

from stem_jobs import (JobError, STORAGE_HINTS, storage_error, error_time,
                       safe_runtime_diagnostic, job_diagnostic_snapshot)
from stem_separation import StemError


class StemRuntime:
    """Lazy account-scoped collections; importing/starting the app does no I/O to Suno."""
    def __init__(self, root, credentials, components, *, local_identity=None):
        self.root = Path(root)
        self.credentials = credentials
        self.components = components
        self.local_identity = local_identity
        self.lock = threading.RLock()
        # Only the currently useful account collection stays open.  Durable
        # journals and verified audio remain on disk; switching back reopens
        # them without holding one collection/task lock set per past account.
        self.collections = OrderedDict()
        self.initial_errors = {}
        self.closed = False

    def _identity(self):
        # The optional provider is a channel-local, independently paired owner,
        # not a JWT parser. It authorizes only access to existing local files.
        identity = self.local_identity() if self.local_identity else ""
        if not identity:
            identity = self.credentials().get("account_id")
        if not isinstance(identity, str) or not identity:
            raise JobError("LOGIN_REQUIRED", "请先在风聆中连接 Suno，再打开分轨与伴奏。")
        return identity

    def _storage_failure(self, key, error):
        previous = self.initial_errors.get(key, {})
        value = {"available": True, "state": "unavailable", "errorCode": error.code,
                 "stage": "initializing", "errorTime": error_time(),
                 "requestId": previous.get("requestId", secrets.token_hex(6)),
                 "submissionState": "unknown"}
        self.initial_errors[key] = safe_runtime_diagnostic(value)
        error.diagnostic = self.initial_errors[key]
        return error

    def _retire_inactive_collections(self, keep):
        """Release idle account collections without touching durable data."""
        for key, collection in list(self.collections.items()):
            if key == keep or collection.activity_busy():
                continue
            try:
                collection.close()
            except JobError as error:
                if error.code == "BUSY":
                    continue
                raise
            self.collections.pop(key, None)

    def _current(self):
        from stem_collection import StemTaskCollection
        from stem_pacing import StemPacing
        from stem_suno import SunoStemAdapter
        with self.lock:
            if self.closed:
                raise JobError("APP_CLOSING", "软件正在退出，请重新打开后再试。")
            identity = self._identity()
            if not identity:
                raise JobError("LOGIN_REQUIRED", "请先在风聆中连接 Suno，再打开分轨与伴奏。")
            key = hashlib.sha256(identity.encode()).hexdigest()
            self._retire_inactive_collections(key)
            if key not in self.collections:
                ffmpeg, ffprobe = self.components()
                # Tokens may refresh, but this collection must never change
                # account even if login changes while components are loading.
                def owned_credentials():
                    current = self.credentials()
                    if current.get("account_id") != identity:
                        raise JobError("ACCOUNT_CHANGED", "Suno 账号已变化，请重新查看当前账号的分轨任务。原任务保留，不会重复提交。")
                    return current
                def owned_identity():
                    if self._identity() != identity:
                        raise JobError("ACCOUNT_CHANGED", "Suno 账号已变化，原本机结果保留。")
                    return identity
                owned_identity()
                adapter = SunoStemAdapter(owned_credentials, ffmpeg=ffmpeg)
                try:
                    collection = StemTaskCollection(self.root / key, owned_identity, adapter,
                                                    ffmpeg=ffmpeg, ffprobe=ffprobe, pacing_factory=StemPacing)
                except OSError as error:
                    raise self._storage_failure(key, storage_error(error)) from None
                except JobError as error:
                    if error.code in STORAGE_HINTS:
                        self._storage_failure(key, error)
                    raise
                # Register before the last identity check: a local verifier may
                # already be running and must remain owned until it releases.
                self.collections[key] = collection
                try:
                    owned_identity()
                except Exception:
                    if not collection.activity_busy():
                        collection.close()
                        self.collections.pop(key, None)
                    raise
                self.initial_errors.pop(key, None)
            self.collections.move_to_end(key)
            return self.collections[key]

    def snapshot(self):
        try:
            result = self._current().snapshot()
            try:
                online = self.credentials().get("account_id") == self._identity()
            except JobError:
                online = False
            if not online:
                result.update(canSubmit=False, canResume=False, canRefresh=False, localOnly=True)
                if result.get("state") == "ready":
                    result["message"] = "当前登录已过期；已验证本机原账号和音轨，可继续试听与导出。新分离或云端查询需重新连接。"
                elif not result.get("busy"):
                    result["message"] += " 请重新连接原账号后再提交或查询云端任务。"
            return result
        except JobError as error:
            result = {"ok": True, "state": "login_required" if error.code == "LOGIN_REQUIRED" else "unavailable", "trial": True, "localFile": False,
                    "message": str(error), "errorCode": error.code, "busy": False,
                    "canSubmit": False, "canRefresh": False, "canResume": False,
                    "canNew": False, "canSelect": False, "history": [], "currentTaskId": ""}
            diagnostic = getattr(error, "diagnostic", None)
            if diagnostic:
                result.update(safe_runtime_diagnostic(diagnostic))
                result["supportText"] = ("风聆Studio 分轨排障信息\n错误代码：" + result["errorCode"]
                    + "\n失败阶段：" + result["stage"] + "\n错误时间：" + result["errorTime"]
                    + "\n请求编号：" + result["requestId"] + "\n请保留原任务记录，不要重复分离。")
            return result

    def diagnostic_snapshot(self, account_id):
        """Read only the caller-verified account; never initialize or authenticate."""
        if not isinstance(account_id, str) or not account_id or len(account_id) > 1024:
            return {"available": False, "state": "not_loaded"}
        key = hashlib.sha256(account_id.encode()).hexdigest()
        with self.lock:
            if key in self.collections:
                return safe_runtime_diagnostic(self.collections[key].diagnostic_snapshot(account_key=key))
            if key in self.initial_errors:
                return safe_runtime_diagnostic(self.initial_errors[key])
        return self._disk_diagnostic(key)

    def _disk_diagnostic(self, key):
        """Bounded current-task journals only, with no-follow directory handles."""
        from stem_local import source_diagnostic_snapshot
        from stem_jobs import StemJobs, safe_preflight_record
        descriptors = []
        def directory(path, parent=None):
            if not compat.supports_dir_fd:
                # Windows 没有 dir_fd：逐级用完整路径，并拒绝链接和重解析点。
                full = Path(path) if parent is None else Path(parent) / path
                info = os.lstat(full)
                if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                    raise ValueError()
                if not stat.S_ISDIR(info.st_mode):
                    raise NotADirectoryError(str(full))
                return full
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            descriptors.append(fd)
            return fd
        def document(parent, name, limit):
            try:
                if not compat.supports_dir_fd:
                    fd = compat.os_open(Path(parent) / name, os.O_RDONLY | compat.O_NOFOLLOW)
                else:
                    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            except FileNotFoundError:
                return None
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
                    raise ValueError()
                raw = os.read(fd, limit + 1)
                if len(raw) > limit:
                    raise ValueError()
                value = json.loads(raw)
                if not isinstance(value, dict):
                    raise ValueError()
                return value
            finally:
                os.close(fd)
        try:
            base = directory(self.root)
            account = directory(key, base)
            index = document(account, "index.json", 1024 * 1024)
            if index is None:
                return {"available": False, "state": "not_loaded"}
            current, entries = index.get("current"), index.get("tasks")
            if (index.get("version") != 1 or not isinstance(current, str)
                    or not re.fullmatch(r"[a-f0-9]{16}", current)
                    or not isinstance(entries, list) or not 1 <= len(entries) <= 5000):
                raise ValueError()
            matches = [entry for entry in entries if isinstance(entry, dict) and entry.get("id") == current]
            if len(matches) != 1:
                raise ValueError()
            entry = matches[0]
            if entry.get("account") not in {None, key}:
                raise ValueError()
            storage = entry.get("storage", "task")
            if storage == "legacy" and entry.get("account") == key:
                task = account
            elif storage == "task":
                tasks = directory("tasks", account)
                task = directory(current, tasks)
            else:
                raise ValueError()
            source = document(task, "source.json", 4096)
            try:
                separation = directory("separation", task)
            except FileNotFoundError:
                record = None
                preflight = None
            else:
                record = document(separation, "task.json", 16384)
                preflight = document(separation, "preflight.json", 4096) if record is None else None
                if preflight is not None:
                    preflight = safe_preflight_record(preflight)
                    if preflight is None:
                        raise ValueError()
            for value in (source, record, preflight):
                if value is not None and (value.get("account") != key or entry.get("account") != key):
                    raise ValueError()
            if record is not None:
                mode = record.get("mode", "lead_vocal")
                if mode not in {"lead_vocal", "auto_split"} or (record.get("receipt") is not None
                        and not StemJobs._valid_receipt(record["receipt"], mode)):
                    raise ValueError()
                return job_diagnostic_snapshot(record)
            if preflight is not None:
                return job_diagnostic_snapshot(preflight)
            if source is not None:
                return source_diagnostic_snapshot(source)
            return {"available": True, "state": "idle", "submissionState": "not_sent"}
        except FileNotFoundError:
            return {"available": False, "state": "not_loaded"}
        except (OSError, ValueError, TypeError, UnicodeError):
            return {"available": False, "state": "unavailable"}
        finally:
            for fd in reversed(descriptors):
                os.close(fd)

    @property
    def workspace(self):
        try:
            return self._current().workspace
        except JobError:
            return None

    def activity_busy(self):
        if not self.lock.acquire(blocking=False):
            return True
        try:
            return any(task.activity_busy() for task in self.collections.values())
        finally:
            self.lock.release()

    def close(self):
        with self.lock:
            if self.activity_busy():
                raise JobError("BUSY", "分轨任务仍在运行，请等当前步骤完成后退出。")
            for task in self.collections.values():
                task.close()
            self.closed = True

    def start(self, *args, **kwargs):
        return self._current().start(*args, **kwargs)

    def prepare_web_handoff(self, url, *, mode="lead_vocal", auto_submit=False, confirmed=False):
        return self._current().prepare_web_handoff(url, mode=mode, auto_submit=auto_submit, confirmed=confirmed)

    def web_submission_event(self, task_id, kind):
        return self._current().web_submission_event(task_id, kind)

    def list_web_results(self, task_id):
        return self._current().list_web_results(task_id)

    def import_web_result(self, task_id, bank_id):
        return self._current().import_web_result(task_id, bank_id)

    def stage(self, *args, **kwargs):
        return self._current().stage(*args, **kwargs)

    def resume(self, *args, **kwargs):
        return self._current().resume(*args, **kwargs)

    def refresh_async(self):
        return self._current().refresh_async()

    def pause(self):
        return self._current().pause()

    def new_task(self):
        return self._current().new_task()

    def defer_current(self, *, confirmed=False):
        return self._current().defer_current(confirmed=confirmed)

    def select_task(self, task_id):
        return self._current().select_task(task_id)


def _trace_export(*args):
    """Windows export diagnostics only; never able to change an export result."""
    try:
        from stem_workspace import trace_export
        trace_export(*args)
    except Exception:
        pass


def _log_export_failure(error):
    try:
        from stem_workspace import log_export_failure
        log_export_failure("http", error)
    except Exception:
        pass


class StemExports:
    """One preparation at a time; response loss is reconciled by GET, not another job."""
    def __init__(self, reserve, workspace):
        self.reserve = reserve
        self.workspace = workspace
        self.lock = threading.RLock()
        self.record = None
        self.owner = None

    def _release_previous(self):
        if self.owner is not None and self.record and self.record.get("key"):
            release = getattr(self.owner, "release_prepared", None)
            if callable(release):
                release(self.record["key"])

    def snapshot(self, request_id=None):
        with self.lock:
            if not self.record:
                return {"ok": True, "export": None}
            if request_id is not None and request_id != self.record["id"]:
                raise JobError("EXPORT_NOT_FOUND", "该导出记录已更换，请重新检测当前导出。")
            if self.workspace() is not self.owner:
                raise JobError("ACCOUNT_CHANGED", "账号或歌曲已变化，请返回原任务查看导出。")
            record, owner = self.record, self.owner
            key = record.get("key") if record["state"] == "ready" else None
        # Even filesystem metadata can stall on a slow disk. Never hold the
        # export state lock during availability checks or file verification.
        valid = getattr(owner, "prepared_export_valid", None)
        if key is not None and callable(valid):
            _trace_export("verify", "advisory")
        available = key is None or not callable(valid) or valid(key)
        expired = False
        with self.lock:
            if self.record is not record or self.owner is not owner:
                raise JobError("EXPORT_NOT_FOUND", "该导出记录已更换，请重新检测当前导出。")
            if self.workspace() is not owner:
                raise JobError("ACCOUNT_CHANGED", "账号或歌曲已变化，请返回原任务查看导出。")
            if record["state"] == "ready" and not available:
                record.update(state="expired", message="下载准备已过期或临时文件已不可用，请重新点击下载以重新打包。已有音轨保留，不会重新分离。")
                expired = True
            result = {"ok": True, "export": dict(self.record)}
        if expired:
            _log_export_failure("EXPORT_EXPIRED")
        return result

    def start(self, kind, fmt):
        with self.lock:
            workspace = self.workspace()
            if workspace is None:
                raise JobError("NOT_READY", "请先完成分轨并取回音轨，再下载。")
            if not isinstance(kind, str) or not isinstance(fmt, str) or not workspace.can_save(kind, fmt):
                raise JobError("INVALID_EXPORT", "请选择有效的音轨和格式。")
            if self.record and self.record["state"] == "preparing":
                return self.snapshot()
        # Never acquire the application's activity lock while holding this
        # manager lock: shutdown/clear used to acquire them in reverse order.
        release = self.reserve()
        handed_to_worker = False
        try:
            with self.lock:
                if self.record and self.record["state"] == "preparing":
                    return self.snapshot()
                try:
                    unchanged = self.workspace() is workspace
                except Exception:
                    raise JobError("ACCOUNT_CHANGED", "暂时无法确认当前账号和歌曲，请重新检测后再导出。") from None
                if not unchanged:
                    raise JobError("ACCOUNT_CHANGED", "账号或歌曲已变化，请返回原任务再导出。")
                try:
                    self._release_previous()
                except Exception:
                    raise JobError("EXPORT_BUSY", "上次导出仍在保存，请稍后重试。已有音轨不受影响。") from None
                self.owner = workspace
                record = {"id": secrets.token_hex(12), "state": "preparing",
                          "message": "正在准备音轨、转换格式和打包，请勿重复点击……"}
                self.record = record
                def worker():
                    try:
                        _trace_export("ensure")
                        key = workspace.prepare_export(kind, fmt)
                        if not isinstance(key, str) or not re.fullmatch(
                                r"(?:remove|extract|pair|all|track-\d{2}|selection-[a-f0-9]{16})-(?:mp3|wav)", key):
                            raise ValueError()
                        with self.lock:
                            record.update(state="ready", key=key,
                                message="文件已准备并校验，可以下载。不会重新分离。")
                    except Exception as error:
                        message = (str(error) if isinstance(error, StemError) else
                                   "文件准备未完成，请检查磁盘空间与文件夹权限后重试。")
                        with self.lock:
                            record.update(state="failed", message=message + " 已有分轨结果保留，不要重新分离。")
                        _log_export_failure(error)
                    finally:
                        release()
                try:
                    threading.Thread(target=worker, daemon=True, name="stem-export").start()
                    handed_to_worker = True
                except Exception:
                    record.update(state="failed", message="无法启动文件准备，请稍后重试。分轨结果仍保留。")
                return self.snapshot()
        finally:
            if not handed_to_worker:
                release()

    def clear(self):
        with self.lock:
            if self.record and self.record["state"] == "preparing":
                raise JobError("BUSY", "正在准备导出文件，请完成后再切换歌曲。")
            self._release_previous()
            self.record = self.owner = None
