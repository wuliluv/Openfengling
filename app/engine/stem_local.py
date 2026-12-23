"""One whole local audio -> Suno upload -> durable two-stem job (local trial).

Upload tickets/auth never go on disk. The journal fences each mutating step;
an ambiguous upload is not automatically replayed. Original files stay intact.
"""
import json
import hashlib
import math
import os
import platform_compat as compat
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time

from stem_jobs import (JobError, StemJobs, close_session, storage_error,
                       error_time, safe_diagnostic, safe_runtime_diagnostic, UPSTREAM_HINTS,
                       DIAGNOSTIC_DETAIL_FIELDS)
from stem_suno import valid_id

MAX_SOURCE_BYTES = 160 * 1024 * 1024
EXTENSIONS = {"mp3", "wav", "m4a", "aif", "aiff", "flac"}
PHASES = {
    "validating": "正在检查整首音频的格式、时长和可读性……",
    "initializing": "正在向 Suno 申请上传整首音频……",
    "uploading": "正在上传整首音频到 Suno，不会切成碎片……",
    "finishing": "音频已发送，正在等待 Suno 确认……",
    "processing": "Suno 正在处理原音频，完成后会自动开始分离……",
    "creating_clip": "正在确认原音频的 Suno 歌曲记录……",
    "clip_ready": "原音频已上传，正在衔接分离任务……",
    "unknown": "上次上传没有完整结束，已保留记录并停止重复提交。请用原账号到 Suno 核对，不要删除记录后重试。",
    "failed": "音频检查未通过，尚未上传。请选择有效的音频文件。",
}
SOURCE_FAILURE_CODES = {
    "SUBMISSION_UNKNOWN", "PREFLIGHT_FAILED", "RECEIPT_SAVE_FAILED",
    "SOURCE_UNCONFIRMED", "SOURCE_STORAGE", "SOURCE_REJECTED", "SOURCE_WAIT",
    "ACCOUNT_CHANGED", "LOGIN_REQUIRED", "REMOTE_ADDRESS", "REMOTE_RECEIPT",
    "UPLOAD_TICKET", "UPLOAD_HTTP", "UPLOAD_TLS", "UPLOAD_PROXY", "UPLOAD_TIMEOUT", "UPLOAD_NETWORK",
    "SUNO_TLS", "SUNO_PROXY", "SUNO_TIMEOUT", "SUNO_NETWORK", "SUNO_HTTP",
    "SUNO_LOGIN", "SUNO_RATE_LIMIT", "SUNO_CREDITS", "SUNO_VERIFICATION", "SUNO_CONTENT_REJECTED",
    "UNRESOLVED_SOURCE", "SOURCE_CONFIRM_DIFFERENT", "SOURCE_INCOMPLETE", "SOURCE_AUDIO", "SOURCE_SPACE", "STATE_INVALID",
}
SOURCE_PREPARE_HINTS = {
    "UNRESOLVED_SOURCE": "这份音频仍有结果未明的原任务，请先在历史记录中核对。",
    "SOURCE_CONFIRM_DIFFERENT": "旧待核对任务没有可靠的音频摘要，请先确认这次选择的是另一首歌曲。",
    "SOURCE_INCOMPLETE": "未收到完整音频，请重新选择文件。",
    "SOURCE_AUDIO": "音频无法完整读取，或时长超过 12 分钟，请选择有效的 MP3/WAV 等音频文件。",
    "SOURCE_SPACE": "可用空间不足，请至少预留 600 MB 后再试。",
    "SOURCE_STORAGE": "本地任务记录未能保存，请检查磁盘空间和权限。",
    "ACCOUNT_CHANGED": "Suno 账号已变化，请重新连接原账号。",
    "LOGIN_REQUIRED": "请先连接 Suno 原账号。",
    "STATE_INVALID": "历史任务记录缺失或无法确认，请保留已有记录并联系客服核对。",
}
SOURCE_FAILURE_CODES.update(UPSTREAM_HINTS)


def source_diagnostic_snapshot(source):
    """No file names, account hashes, song IDs or network response text."""
    if (not isinstance(source, dict) or not isinstance(source.get("phase"), str) or source["phase"] not in PHASES
            or not isinstance(source.get("requestId"), str) or not re.fullmatch(r"[a-f0-9]{12}", source["requestId"])):
        return {"available": False, "state": "unavailable"}
    phase = source["phase"]
    value = {"available": True, "state": phase, "requestId": source.get("requestId"),
             "submissionState": "unknown" if phase == "unknown" else "not_sent"}
    if phase in {"unknown", "failed"}:
        code = source.get("errorCode")
        value.update(errorCode=code if isinstance(code, str) and code in SOURCE_FAILURE_CODES else "SOURCE_UNCONFIRMED",
                     stage=source.get("stage", "source_upload"), errorTime=source.get("errorTime"),
                     httpStatus=source.get("httpStatus"), upstreamCode=source.get("upstreamCode"),
                     preflightStep=source.get("preflightStep"))
    return safe_runtime_diagnostic(value)


def prepare_audio(source, destination, *, ffmpeg, ffprobe):
    """Decode the entire file, reject video/overlong media; never alter source."""
    try:
        probe = subprocess.run([str(ffprobe), "-v", "error", "-protocol_whitelist", "file,pipe", "-show_streams", "-show_format", "-of", "json", str(source)],
                               capture_output=True, timeout=20, check=True, **compat.no_window_kwargs())
        data = json.loads(probe.stdout)
        streams = data["streams"]
        audio = [s for s in streams if s.get("codec_type") == "audio"]
        # Embedded album cover is fine, a moving picture is not.
        video = [s for s in streams if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic")]
        duration = float(data["format"]["duration"])
        if len(audio) != 1 or video or not math.isfinite(duration) or not 0 < duration <= 720:
            raise ValueError()
        if shutil.disk_usage(destination.parent).free < 600 * 1024 * 1024:
            raise JobError("SOURCE_SPACE", "可用空间不足，请至少预留 600 MB 后再试。本次未上传。")
        subprocess.run([str(ffmpeg), "-nostdin", "-v", "error", "-xerror", "-n", "-protocol_whitelist", "file,pipe", "-i", str(source),
                        "-map", "0:a:0", "-vn", "-ar", "44100", "-ac", "2", "-c:a", "pcm_s16le", str(destination)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=180, check=True, **compat.no_window_kwargs())
        if not 44 < destination.stat().st_size <= MAX_SOURCE_BYTES:
            raise ValueError()
        return duration
    except JobError:
        raise
    except Exception:
        raise JobError("SOURCE_AUDIO", "这不是可完整读取的单音轨音频，或时长超过 12 分钟。请导出 MP3/WAV 等音频后再试，不要选择 MP4 视频。本次未上传。") from None


class LocalStemJobs:
    """Wrap the existing charged-job fence. All public actions are serialized."""
    def __init__(self, root, account, adapter, *, ffmpeg, ffprobe, restore_local=True, pacing=None):
        self.root = Path(root)
        if self.root.is_symlink():
            raise JobError("SOURCE_STATE", "测试目录不能是符号链接。")
        try:
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(self.root, 0o700)
        except OSError as error:
            raise storage_error(error) from None
        self.jobs = StemJobs(self.root / "separation", account, adapter, pacing=pacing)
        self.account, self.adapter = account, adapter
        self.ffmpeg, self.ffprobe = ffmpeg, ffprobe
        self.lock = threading.RLock()
        self.worker = None
        self.receiving = False
        self.note = ""
        self.source_guard = None
        self.source = None
        self.source_saved = True
        self.path = self.root / "source.json"
        try:
            if self.path.exists() or self.path.is_symlink():
                if self.path.is_symlink() or self.path.stat().st_size > 4096:
                    raise ValueError()
                data = json.loads(self.path.read_text())
                if (not isinstance(data, dict) or data.get("phase") not in PHASES
                        or not isinstance(data.get("account"), str) or len(data["account"]) != 64
                        or not isinstance(data.get("requestId"), str) or len(data["requestId"]) != 12):
                    raise ValueError()
                self.source = {k: data[k] for k in ("phase", "account", "requestId")}
                mode = data.get("mode", "lead_vocal")
                if mode not in {"lead_vocal", "auto_split"}:
                    raise ValueError()
                self.source["mode"] = mode
                for key in ("uploadId", "clipId"):
                    if key in data:
                        self.source[key] = valid_id(data[key])
                if "contentSha256" in data:
                    if not isinstance(data["contentSha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", data["contentSha256"]):
                        raise ValueError()
                    self.source["contentSha256"] = data["contentSha256"]
                if data.get("failedPhase") in PHASES:
                    self.source["failedPhase"] = data["failedPhase"]
                diagnostic = safe_diagnostic({"code": data.get("errorCode"),
                    **{key: data.get(key) for key in DIAGNOSTIC_DETAIL_FIELDS}})
                if diagnostic and diagnostic["code"] in SOURCE_FAILURE_CODES:
                    self.source["errorCode"] = diagnostic["code"]
                    self.source.update({key: diagnostic[key] for key in DIAGNOSTIC_DETAIL_FIELDS if key in diagnostic})
                # No auto-upload or generation after restart. Even a completed
                # upload does not imply a charged request was never sent.
                if self.source["phase"] not in {"failed", "clip_ready"}:
                    if self.source["phase"] != "unknown":
                        self.source["failedPhase"] = self.source["phase"]
                    self.source["phase"] = "unknown"
        except Exception:
            self.jobs.close()
            raise JobError("SOURCE_STATE", "本地音频任务记录无法读取，已停止提交，请保留测试目录。") from None
        if restore_local:
            try:
                self.jobs.restore_local_async(self.ffmpeg)
            except Exception:
                self.jobs.close()
                raise

    @property
    def workspace(self):
        return self.jobs.workspace

    def _busy(self):
        return self.receiving or bool(self.worker and self.worker.is_alive())

    def activity_busy(self):
        """A short, non-blocking activity probe for window/update interlocks."""
        return self._busy() or self.jobs.busy

    def can_release(self):
        """Idle durable tasks can be reopened without losing submission fences."""
        return not self.activity_busy() and self.jobs.record_saved and self.source_saved

    def can_archive(self):
        """Completed, failed, or proven never-sent durable tasks can be kept."""
        with self.lock:
            if self.jobs.closed or not self.can_release():
                return False
            if self.jobs.record:
                record = self.jobs.record
                return (record["state"] in {"ready", "failed"}
                        or (record["state"] == "prepared" and not record.get("receipt")
                            and not record.get("webHandoff")))
            return bool(self.source and self.source["phase"] == "failed")

    def can_defer(self):
        """Unresolved, durable journals may be kept pending, never reset."""
        with self.lock:
            return (not self.jobs.closed and self.can_release()
                    and ((self.jobs.record is not None and self.jobs.record["state"] in {"unknown", "pending", "paused"})
                         or (self.jobs.record is None and self.source is not None
                             and self.source["phase"] == "unknown" and not self._can_resume())))

    def _check(self):
        self.jobs._require_open()
        identity = self.jobs._identity()
        if self.source and identity != self.source["account"]:
            raise JobError("ACCOUNT_CHANGED", "请切回上传原音频时的 Suno 账号，当前任务已保留。")
        return identity

    def _save(self, phase, **fields):
        with self.lock:
            self.source_saved = False
            self.source.update(phase=phase, **fields)
            if phase not in {"unknown", "failed"}:
                for key in ("failedPhase", "errorCode", *DIAGNOSTIC_DETAIL_FIELDS):
                    self.source.pop(key, None)
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(mode="w", dir=self.root, delete=False) as out:
                    temporary = Path(out.name)
                    os.chmod(temporary, 0o600)
                    json.dump(self.source, out)
                    out.flush()
                    os.fsync(out.fileno())
                os.replace(temporary, self.path)
                compat.fsync_directory(self.root)
                self.source_saved = True
            except OSError:
                raise JobError("SOURCE_STORAGE", "任务记录无法保存，已停止后续提交。请检查磁盘空间，保留当前窗口。") from None
            finally:
                if temporary:
                    temporary.unlink(missing_ok=True)

    def snapshot(self):
        with self.lock:
            result = self.jobs.snapshot()
            busy = self._busy()
            # Local-file separation is no longer a product capability. Keep
            # this wrapper so older durable task journals/results can still be
            # opened, diagnosed and downloaded without deleting customer data.
            result.update(localFile=False)
            if not self.source and not self.jobs.record:
                try:
                    self.jobs._identity()
                except JobError as error:
                    result.update(canSubmit=False, message=str(error))
            if self.source and not self.jobs.record:
                phase = self.source["phase"]
                result["mode"] = self.source.get("mode", "lead_vocal")
                result.update(state=phase, message=self.note or PHASES[phase], canSubmit=phase == "failed" and not busy,
                              canRefresh=False, canPause=False)
                if phase != "failed":
                    try:
                        self._check()
                    except JobError as error:
                        result.update(state="account_required", message=str(error), canSubmit=False)
                if phase in {"unknown", "failed"}:
                    diagnostic = source_diagnostic_snapshot(self.source)
                    result.update({key: diagnostic[key] for key in ("errorCode", "requestId", "submissionState", *DIAGNOSTIC_DETAIL_FIELDS) if key in diagnostic})
                    code = diagnostic.get("errorCode", "SOURCE_UNCONFIRMED")
                    step = self.source.get("failedPhase", "unknown")
                    result["supportText"] = ("风聆Studio 伴奏本地测试\n错误代码：" + code + "\n失败阶段：" + step
                                             + "\n请求编号：" + self.source["requestId"] + "\n自动重复上传：禁止")
                    if "errorTime" in diagnostic:
                        result["supportText"] += "\n错误时间：" + diagnostic["errorTime"]
                    if "stage" in diagnostic:
                        result["supportText"] += "\n诊断阶段：" + diagnostic["stage"]
                    for key, label in (("httpStatus", "上游 HTTP 状态："), ("upstreamCode", "上游错误分类：")):
                        if key in diagnostic:
                            result["supportText"] += "\n" + label + str(diagnostic[key])
                    if not self.note and phase == "failed":
                        result["message"] = SOURCE_PREPARE_HINTS.get(code, UPSTREAM_HINTS.get(code, PHASES["failed"])) + " 本次尚未上传到 Suno，未因本次操作扣积分。"
                    elif not self.note and step != "unknown":
                        result["message"] = PHASES["unknown"] + " 失败阶段：" + step + "；错误代码：" + code + "。"
            if busy:
                result.update(canSubmit=False, canRefresh=False, canPause=False, busy=True)
            elif self.source and self.source["phase"] != "failed":
                result["canSubmit"] = False
            result["canResume"] = self._can_resume() and not busy and result["state"] != "account_required"
            if result["canResume"]:
                result["recoveryKind"] = self._recovery_kind()
                if result["recoveryKind"] == "upload_processing":
                    result["message"] = "原音频已发送，尚未提交分离。可继续检查这次上传，不会重复上传；确认完成后继续分离会按 Suno 规则消耗积分。"
                else:
                    result["message"] = "原歌曲已上传，但分离尚未提交。网络恢复后可点击“继续分离”，无需重新上传；开始分离会按 Suno 规则消耗积分。"
                if self.source.get("errorCode") in UPSTREAM_HINTS:
                    result["message"] = UPSTREAM_HINTS[self.source["errorCode"]] + " " + result["message"]
            if not self.jobs.record and self.jobs.preflight_record:
                # The separation preflight may fail after the source upload
                # completed. Keep that latest diagnostic, not the generic
                # source-upload wrapper which caught it on the way out.
                preflight = self.jobs.snapshot()
                for key in ("errorCode", "requestId", "submissionState", "supportText", *DIAGNOSTIC_DETAIL_FIELDS):
                    result.pop(key, None)
                    if key in preflight:
                        result[key] = preflight[key]
            return result

    def diagnostic_snapshot(self, *, account_key=None):
        with self.lock:
            if account_key is not None and any(record and record.get("account") != account_key
                                               for record in (self.jobs.record, self.source, self.jobs.preflight_record)):
                return {"available": False, "state": "unavailable"}
            if self.jobs.record or self.jobs.preflight_record or not self.source:
                return self.jobs.diagnostic_snapshot()
            return source_diagnostic_snapshot(self.source)

    def _recovery_kind(self):
        source = self.source or {}
        if self.jobs.closed or self.jobs.busy:
            return ""
        record = self.jobs.record
        known_clip = source.get("phase") == "clip_ready" or (
            source.get("phase") == "unknown" and source.get("failedPhase") == "clip_ready")
        if known_clip and source.get("clipId") and (record is None or (
                record["state"] == "prepared" and self.jobs.record_saved)):
            return "clip_ready"
        processing = source.get("phase") == "processing" or (
            source.get("phase") == "unknown" and source.get("failedPhase") == "processing")
        # Only a confirmed upload-finish checkpoint may be resumed. A missing
        # initialize-clip response is NOT permission to send that mutation again.
        if processing and source.get("uploadId") and not source.get("clipId") and record is None:
            return "upload_processing"
        return ""

    def _can_resume(self):
        return bool(self._recovery_kind())

    def resume(self, *, confirmed=False):
        with self.lock:
            self._check()
            if confirmed is not True:
                raise JobError("CONFIRM_COST", "请确认继续分离可能消耗 Suno 积分。")
            if self._busy() or not self._can_resume():
                raise JobError("BUSY", "当前任务不能安全重新提交，请查询原任务或核对 Suno 记录。")
            self.note = ""
            processing = self._recovery_kind() == "upload_processing"
            self._save("processing" if processing else "clip_ready")
            self.worker = threading.Thread(target=self._resume_upload if processing else self._continue_separation, daemon=True)
            self.worker.start()
            return self.snapshot()

    def _resume_upload(self):
        session = None
        try:
            self._check()
            session, identity = self.jobs._session()
            if identity != self.source["account"]:
                raise JobError("ACCOUNT_CHANGED", "请切回上传原音频时的 Suno 账号。")
            self._complete_upload(session, self.source["uploadId"])
        except Exception as error:
            self._source_failed(error, sent=True)
        finally:
            close_session(session)

    def _complete_upload(self, session, upload_id):
        deadline = time.monotonic() + 300
        while True:
            self._check()
            result = session.upload_status(upload_id)
            if result.get("status") == "complete":
                break
            if result.get("status") in {"error", "failed"}:
                raise JobError("SOURCE_REJECTED", "Suno 未接受这段音频，请在官网查看提示。不会改切片或重复上传。")
            if time.monotonic() > deadline:
                raise JobError("SOURCE_WAIT", "Suno 处理原音频超过 5 分钟，已停止等待。稍后可继续检查原上传，不会再次发送音频。")
            time.sleep(3)
        # Persist the uncertainty fence BEFORE initializing a song. On restart
        # creating_clip is not resumable without its original clip receipt.
        self._save("creating_clip")
        self._check()
        clip_id = valid_id(session.upload_clip(upload_id))
        self._save("clip_ready", clipId=clip_id)
        self._check()
        self.jobs.start("https://suno.com/song/" + clip_id, confirmed=True,
                        mode=self.source.get("mode", "lead_vocal"))

    def _source_failed(self, error, *, sent, stage="source_upload"):
        with self.lock:
            self.note = str(error) if isinstance(error, JobError) else "处理没有完整结束，已停止重复提交。请保留任务记录。"
            if isinstance(error, JobError) and error.code in UPSTREAM_HINTS:
                self.note = UPSTREAM_HINTS[error.code] + " 原任务记录保留，不要重新上传或分离。"
            code = getattr(error, "code", None)
            code = code if isinstance(code, str) and code in SOURCE_FAILURE_CODES else "SOURCE_UNCONFIRMED"
            if not sent:
                self.note = SOURCE_PREPARE_HINTS.get(code, UPSTREAM_HINTS.get(code, "本地音频接收或检查未完成，请重新选择文件。")) + " 本次尚未上传到 Suno，未因本次操作扣积分。"
            diagnostic = safe_diagnostic({"code": code, "stage": stage, "errorTime": error_time(),
                "httpStatus": getattr(error, "http_status", None), "upstreamCode": code if code in UPSTREAM_HINTS else None})
            phase = "unknown" if sent else "failed"
            fields = {"failedPhase": self.source["phase"], "errorCode": diagnostic["code"],
                      **{key: diagnostic[key] for key in DIAGNOSTIC_DETAIL_FIELDS if key in diagnostic}}
            for key in DIAGNOSTIC_DETAIL_FIELDS:
                self.source.pop(key, None)
            self.source.update(fields)
            try:
                self._save(phase, **fields)
            except JobError:
                # A failed durable write must not unlock an older journal.
                self.source["phase"] = "unknown"
                self.source_saved = False
                self.note += " 本地记录保存也未完成，请保留当前窗口，不要再次提交。"

    def _continue_separation(self):
        try:
            self._check()
            self.jobs.start("https://suno.com/song/" + self.source["clipId"], confirmed=True,
                            mode=self.source.get("mode", "lead_vocal"))
        except JobError as error:
            with self.lock:
                self.note = str(error)
        except Exception:
            with self.lock:
                self.note = "分离未确认完成，请重新检测原任务状态，不要重复上传。"

    def stage(self, stream, length, extension, *, confirmed=False, mode="lead_vocal", different_source_confirmed=False):
        if not isinstance(mode, str) or mode not in {"lead_vocal", "auto_split"}:
            raise JobError("INVALID_MODE", "请选择有效的分轨方式。")
        if confirmed is not True:
            raise JobError("CONFIRM_COST", "请先确认有权上传该音频，并了解 Suno 分离会消耗积分。")
        if extension not in EXTENSIONS or isinstance(length, bool) or not 0 < length <= MAX_SOURCE_BYTES:
            raise JobError("SOURCE_FORMAT", "请选择 MP3/WAV/M4A/AIFF/FLAC 音频，单文件不超过 160 MB；不要选择 MP4 视频。")
        with self.lock:
            self.jobs._require_open()
            if self._busy() or self.jobs.record or (self.source and self.source["phase"] != "failed"):
                raise JobError("BUSY", "已有任务正在处理或等待核对，请勿再次上传。")
            identity = self.jobs._identity()
            self.jobs.clear_preflight()
            self.receiving = True
            self.note = ""
            self.source = {"account": identity, "requestId": secrets.token_hex(6), "phase": "validating", "mode": mode}
        path = self.root / ("input-" + secrets.token_hex(8) + "." + extension)
        stage = "source_validation"
        try:
            digest = hashlib.sha256()
            with path.open("xb") as out:
                os.chmod(path, 0o600)
                remaining = length
                while remaining:
                    chunk = stream.read(min(65536, remaining))
                    if not chunk:
                        raise JobError("SOURCE_INCOMPLETE", "未收到完整音频，本次未上传到 Suno，请重新选择文件。")
                    out.write(chunk)
                    digest.update(chunk)
                    remaining -= len(chunk)
                out.flush()
                os.fsync(out.fileno())
            self.source["contentSha256"] = digest.hexdigest()
            if callable(self.source_guard):
                stage = "history_guard"
                self.source_guard(self.source["contentSha256"], different_source_confirmed=different_source_confirmed is True)
            stage = "source_validation"
            self._save("validating")
            with self.lock:
                self.worker = threading.Thread(target=self._run, args=(path,), daemon=True)
                self.worker.start()
        except Exception as error:
            self._source_failed(error, sent=False, stage=stage)
            path.unlink(missing_ok=True)
            raise JobError(self.source.get("errorCode", "SOURCE_UNCONFIRMED"), self.note) from None
        finally:
            with self.lock:
                self.receiving = False
        return self.snapshot()

    def _run(self, source):
        sent = False
        session = None
        wav = self.root / ("source-" + secrets.token_hex(8) + ".wav")
        try:
            prepare_audio(source, wav, ffmpeg=self.ffmpeg, ffprobe=self.ffprobe)
            self._check()
            session, identity = self.jobs._session()
            if identity != self.source["account"]:
                raise JobError("ACCOUNT_CHANGED", "账号已变化，本次未上传。")
            self._save("initializing")
            self._check()
            sent = True
            ticket = session.upload_init()
            upload_id = valid_id(ticket.get("id"))
            self._save("uploading", uploadId=upload_id)
            self._check()
            session.upload_bytes(ticket, wav)
            self._save("finishing")
            self._check()
            session.upload_finish(upload_id)
            self._save("processing")
            self._complete_upload(session, upload_id)
        except Exception as error:
            self._source_failed(error, sent=sent, stage="source_upload" if sent else "source_validation")
        finally:
            close_session(session)
            # Only our copies; never the user's source. Failed mutation journals
            # are retained even when temporary audio is removed.
            source.unlink(missing_ok=True)
            wav.unlink(missing_ok=True)

    def start(self, url, *, confirmed=False, mode="lead_vocal"):
        with self.lock:
            local_failure = (self.source and self.source.get("phase") == "failed"
                             and not self.source.get("uploadId") and not self.source.get("clipId")
                             and self.jobs.record is None)
            if (self.source and not local_failure) or self._busy():
                raise JobError("BUSY", "本窗口已有本地音频任务，请先查询原任务。")
            self.receiving = True
        try:
            return self.jobs.start(url, confirmed=confirmed, mode=mode)
        finally:
            with self.lock:
                self.receiving = False

    def refresh(self):
        with self.lock:
            if self._busy():
                return self.snapshot()
            self._check()
        return self.jobs.refresh()

    def prepare_web_handoff(self, url, *, mode="lead_vocal", auto_submit=False, confirmed=False):
        with self.lock:
            self._check()
            if self._busy():
                raise JobError("BUSY", "本地音频仍在处理，请稍候。")
            if self.source:
                if (self.source.get("phase") != "clip_ready" or not self.source.get("clipId")
                        or self.source.get("mode", "lead_vocal") != mode):
                    raise JobError("BUSY", "请先完成当前整首歌曲上传，不能替换原任务。")
                source_url = "https://suno.com/song/" + self.source["clipId"]
                if url and url != source_url:
                    raise JobError("BUSY", "官网协作必须使用刚上传的原歌曲。")
                url = source_url
            self.receiving = True
        try:
            return self.jobs.prepare_web_handoff(url, mode=mode, auto_submit=auto_submit, confirmed=confirmed)
        finally:
            with self.lock:
                self.receiving = False

    def list_web_results(self):
        with self.lock:
            self._check()
            if self._busy():
                raise JobError("BUSY", "分轨任务正在处理，请稍候。")
            self.receiving = True
        try:
            return self.jobs.list_web_results()
        finally:
            with self.lock:
                self.receiving = False

    def web_submission_event(self, kind):
        with self.lock:
            self._check()
            # A local acknowledgement may arrive during a read-only query.
            # It must not take over or clear that query's receiving flag.
            return self.jobs.web_submission_event(kind)

    def import_web_result(self, bank_id):
        with self.lock:
            self._check()
            if self._busy():
                raise JobError("BUSY", "分轨任务正在处理，请稍候。")
            self.receiving = True
        try:
            return self.jobs.import_web_result(bank_id)
        finally:
            with self.lock:
                self.receiving = False

    def refresh_async(self):
        with self.lock:
            if self._busy():
                return self.snapshot()
            self._check()
            self.jobs.refresh_async()
            return self.snapshot()

    def pause(self):
        with self.lock:
            if self._busy():
                raise JobError("BUSY", "整首音频正在上传，暂不能中断；请等待当前步骤完成。")
            return self.jobs.pause()

    def close(self):
        with self.lock:
            if self._busy():
                raise JobError("BUSY", "本地音频任务尚未结束，请保留当前测试窗口。")
            self.jobs.close()
