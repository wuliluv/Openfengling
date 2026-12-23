"""Local-trial orchestration. No implicit adapter, credentials or remote POST.

An adapter must implement bind_account(identity), returning an immutable session
with account_id, preflight(song_id), submit(song_id), poll(receipt) and
materialize(clips, pair, directory). The session MUST pin credentials to that
identity (never consult mutable global login state), with bounded I/O timeouts.
Submission is never automatically
retried. A durable fence survives timeout/crash; refresh only queries a receipt.
"""
import errno
import hashlib
import json
import os
import platform_compat as compat
from platform_compat import fcntl
from pathlib import Path
import re
import secrets
import stat
import tempfile
import threading
import time

from stem_separation import song_id, validate_pair, UUID_RE, StemError
from stem_links import MESSAGES as LINK_HINTS


class JobError(Exception):
    def __init__(self, code, message, *, http_status=None, preflight_step=None, retry_after=None):
        self.code = code
        # An integer only: never retain response objects, bodies or headers.
        self.http_status = http_status if type(http_status) is int and 100 <= http_status <= 599 else None
        self.retry_after = retry_after if type(retry_after) is int and 0 <= retry_after <= 31536000 else None
        self.preflight_step = preflight_step if isinstance(preflight_step, str) and preflight_step in {"link_resolution", "song_lookup", "verification_check"} else None
        super().__init__(message)


def close_session(session):
    """Release a per-operation connection pool without hiding task outcome."""
    close = getattr(session, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


TEXT = {
    "idle": "粘贴 Suno 已生成歌曲的链接，勾选确认后开始分轨；完成后再选要下载的音轨。",
    "prepared": "本任务尚未发送到 Suno，未因本次操作扣积分。排除提示的问题后，可再次点击开始分离。",
    "submitting": "正在提交分离，请勿重复点击。",
    "pending": "分轨已提交，风聆会自动查询并取回结果。",
    "paused": "已停止自动查询；云端任务可能继续处理，这不会撤销扣费。",
    "unknown": "暂时无法确认上次分离是否已提交或扣积分，已暂停再次分离。请先用原账号到 Suno 查看任务和积分记录；仍无法确认时，复制下方排障信息联系客服。不要删除任务记录或反复提交。",
    "failed": "Suno 返回处理失败。请保留任务记录，不要连续重试。",
    "ready": "分离完成，音轨已取回并校验。试听和本地导出不会重新分离。",
    "preparing": "Suno 已完成，正在逐轨取回并校验音轨。",
}

DIAGNOSTIC_CODES = {
    "WEB_HANDOFF_PENDING", "WEB_RESULT_LIMIT", "WEB_RESULT_STALE",
    "PREPARE_WRITE_FAILED", "PREPARE_NOT_SENT", "PREPARE_RECOVERY_UNSAVED", "INVALID_RECEIPT",
    "SUBMISSION_UNKNOWN", "RECEIPT_SAVE_FAILED", "RECOVERY_UNCONFIRMED",
    "SAVE_FAILED", "INVALID_AUDIO", "INVALID_RESULT", "NOT_READY",
}
RECEIPT_ISSUES = {
    "not_object", "missing_ids", "unexpected_fields", "ids_not_list",
    "wrong_id_count", "invalid_id", "duplicate_id",
}
UPSTREAM_HINTS = {
    "SUNO_LOGIN": "Suno 登录已失效，请重新连接原账号。",
    "SUNO_RATE_LIMIT": "Suno 暂时限制请求频率，请稍后再查询原任务。",
    "SUNO_CREDITS": "Suno 返回积分或套餐限制，请到官网核对余额和分离权限。",
    "SUNO_VERIFICATION": "Suno 要求这个账号先在官网验证一次。已连接登录助手时，点「开始分轨」会自动在浏览器里打开这首歌并提交；否则请先在 Suno 官网完成验证，再回来重试。",
    "SUNO_FORBIDDEN": "Suno 拒绝了这次请求（HTTP 403）。目前无法据此确定是账号权限还是连接校验问题，请复制排障信息联系客服。",
    "SUNO_RESPONSE": "Suno 返回的数据格式无法识别，请复制排障信息联系客服；不需要重新安装软件或反复换链接。",
    "SUNO_CHECK_RESPONSE": "Suno 的验证检查未返回可确认的结果，软件已停止提交。请复制排障信息联系客服。",
    "SOURCE_NOT_READY": "这首歌尚未生成完成，或当前连接的 Suno 账号无法读取它，请核对歌曲和账号。",
    "SUNO_CONTENT_REJECTED": "Suno 拒绝处理这段音频，请到官网查看内容提示。",
    "SUNO_TLS": "与 Suno 的安全连接中断，请检查网络或 VPN。",
    "SUNO_PROXY": "连接 Suno 的代理不可用，请检查 VPN。",
    "SUNO_TIMEOUT": "等待 Suno 响应超时，请检查网络。",
    "SUNO_NETWORK": "与 Suno 通信未完成，请检查网络。",
    "SUNO_HTTP": "Suno 服务暂未返回成功结果，请稍后查询原任务。",
}
UPSTREAM_HINTS.update(LINK_HINTS)
RESULT_HINTS = {
    "RESULT_DOWNLOAD": "音轨未能下载。",
    "RESULT_PERMISSION": "这条音轨的播放地址暂不可用，请核对原账号。",
    "RESULT_INCOMPLETE": "音轨传输不完整，已丢弃不完整的文件。",
    "RESULT_NETWORK": "音轨下载连接中断，请检查网络。",
    "RESULT_TIMEOUT": "音轨下载超时，请检查网络。",
    "RESULT_TLS": "音轨服务器证书验证未通过，请检查系统时间和网络。",
    "RESULT_PROXY": "当前代理配置无法用于下载音轨。",
    "RESULT_RIGHTS": "这条音轨的播放授权暂不可用，请核对原账号。",
    "RESULT_AUDIO": "下载的音轨格式异常或未通过校验。",
    "RESULT_HTTP": "音轨服务器暂时无法提供文件。",
}
STORAGE_HINTS = {
    "STORAGE_PERMISSION": "无法写入分轨任务目录，请检查本机文件夹权限或磁盘是否只读；修复后点击重新检测。已有记录保留，不要删除数据或重复分离。",
    "STORAGE_SPACE": "磁盘可用空间不足，无法准备分轨任务目录。请释放空间后点击重新检测；已有记录保留，不要重复分离。",
    "STORAGE_UNAVAILABLE": "本机分轨任务存储暂不可用，请检查磁盘是否正常连接，稍后重新检测；已有记录保留，不要重复分离。",
}
DIAGNOSTIC_CODES.update(UPSTREAM_HINTS)
DIAGNOSTIC_CODES.update(STORAGE_HINTS)
DIAGNOSTIC_CODES.update(RESULT_HINTS)
DIAGNOSTIC_CODES.add("QUERY_FAILED")
DIAGNOSTIC_CODES.update({
    "SOURCE_UNCONFIRMED", "SOURCE_STORAGE", "SOURCE_REJECTED", "SOURCE_WAIT",
    "PREFLIGHT_FAILED", "ACCOUNT_CHANGED", "LOGIN_REQUIRED", "REMOTE_ADDRESS", "REMOTE_RECEIPT",
    "UPLOAD_TICKET", "UPLOAD_HTTP", "UPLOAD_TLS", "UPLOAD_PROXY", "UPLOAD_TIMEOUT", "UPLOAD_NETWORK",
    "UNRESOLVED_SOURCE", "SOURCE_CONFIRM_DIFFERENT", "SOURCE_CONFIRM_STALE", "SOURCE_INCOMPLETE", "SOURCE_AUDIO", "SOURCE_SPACE", "STATE_INVALID",
})
DIAGNOSTIC_STAGES = {"initializing", "submit", "query", "materialize", "source_upload",
                     "preflight", "source_validation", "history_guard"}
PREFLIGHT_STEPS = {"link_resolution": "识别分享链接", "song_lookup": "读取歌曲", "verification_check": "检查网页验证要求"}
DIAGNOSTIC_DETAIL_FIELDS = ("stage", "errorTime", "httpStatus", "upstreamCode", "preflightStep",
                            "verifiedTracks", "expectedTracks")
DIAGNOSTIC_STATES = set(TEXT) | {"not_loaded", "unavailable", "validating", "initializing", "uploading", "finishing", "processing", "creating_clip", "clip_ready"}
ERROR_TIME_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\Z")
INVALID_RECEIPT_MESSAGE = "已收到 Suno 返回，但任务回执不完整或格式异常，暂时无法确认处理结果或扣积分情况。已暂停再次分离，请先用原账号到 Suno 查看任务；仍无法确认时复制排障信息联系客服。"
# Windows：本机已完成音轨最终没通过校验。只说本机文件，不能被当成云端任务的状态。
LOCAL_RESTORE_FAILED_MESSAGE = "本机已完成音轨未通过校验（只检查了本机文件{}，未连接 Suno）。这不代表云端任务状态，原文件保留。请连接原账号后查询原任务补齐，不要重新分离。"


def error_time():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def storage_error(error):
    number = getattr(error, "errno", None)
    code = ("STORAGE_PERMISSION" if number in {errno.EACCES, errno.EPERM, errno.EROFS} else
            "STORAGE_SPACE" if number in {errno.ENOSPC, errno.EDQUOT} else "STORAGE_UNAVAILABLE")
    return JobError(code, STORAGE_HINTS[code])


def safe_diagnostic(value):
    """Only fixed enums, UTC time and bounded integers; no upstream free text."""
    if not isinstance(value, dict) or not isinstance(value.get("code"), str) or value["code"] not in DIAGNOSTIC_CODES:
        return None
    result = {"code": value["code"]}
    if isinstance(value.get("receiptIssue"), str) and value["receiptIssue"] in RECEIPT_ISSUES:
        result["receiptIssue"] = value["receiptIssue"]
    if isinstance(value.get("stage"), str) and value["stage"] in DIAGNOSTIC_STAGES:
        result["stage"] = value["stage"]
    if isinstance(value.get("errorTime"), str) and ERROR_TIME_RE.fullmatch(value["errorTime"]):
        result["errorTime"] = value["errorTime"]
    if type(value.get("httpStatus")) is int and 100 <= value["httpStatus"] <= 599:
        result["httpStatus"] = value["httpStatus"]
    # Local adapter categories only, never a code copied from response JSON.
    if isinstance(value.get("upstreamCode"), str) and value["upstreamCode"] in UPSTREAM_HINTS:
        result["upstreamCode"] = value["upstreamCode"]
    if isinstance(value.get("preflightStep"), str) and value["preflightStep"] in PREFLIGHT_STEPS:
        result["preflightStep"] = value["preflightStep"]
    done, total = value.get("verifiedTracks"), value.get("expectedTracks")
    if (result.get("stage") == "materialize" and type(total) is int and total in (2, 12)
            and type(done) is int and 0 <= done < total):
        result.update(verifiedTracks=done, expectedTracks=total)
    return result


def retrieval_hint(diagnostic):
    code = diagnostic["code"]
    hint = RESULT_HINTS.get(code)
    if code == "SUNO_RATE_LIMIT" and diagnostic.get("stage") == "materialize":
        hint = "上次取回时 Suno 限制了下载频率。"
    if not hint:
        return ""
    if "verifiedTracks" in diagnostic:
        done, total = diagnostic["verifiedTracks"], diagnostic["expectedTracks"]
        hint = f"已校验 {done}/{total} 轨，第 {done + 1} 轨暂停。" + hint
    return hint + "稍后点“查询原任务”继续取回，已校验文件会保留，无需重新分轨。"


def preflight_hint(diagnostic):
    """Explain only locally classified evidence, never upstream free text."""
    diagnostic = safe_diagnostic(diagnostic) or {}
    step = PREFLIGHT_STEPS.get(diagnostic.get("preflightStep"))
    hint = UPSTREAM_HINTS.get(diagnostic.get("upstreamCode"), "分离前检查未完成，请复制排障信息联系客服。")
    if diagnostic.get("upstreamCode") == "SUNO_VERIFICATION":
        return hint  # 提示本身已说明是官网验证，不再加"检查网页验证要求未通过："前缀。
    return ((step + "未通过：") if step else "") + hint


def safe_runtime_diagnostic(value):
    """Rebuild an export-safe snapshot; input text, paths and account IDs never pass."""
    if not isinstance(value, dict):
        return {"available": False, "state": "unavailable"}
    state = value.get("state")
    state = state if isinstance(state, str) and state in DIAGNOSTIC_STATES else "unavailable"
    result = {"available": value.get("available") is True, "state": state}
    request = value.get("requestId")
    if isinstance(request, str) and re.fullmatch(r"[0-9a-f]{12}", request):
        result["requestId"] = request
    submission = value.get("submissionState")
    if isinstance(submission, str) and submission in {"not_sent", "unknown", "pending", "ready", "failed"}:
        result["submissionState"] = submission
    diagnostic = safe_diagnostic({"code": value.get("errorCode"),
                                  **{key: value.get(key) for key in DIAGNOSTIC_DETAIL_FIELDS}})
    if diagnostic:
        code = diagnostic["code"]
        result.update(errorCode=code, message=UPSTREAM_HINTS.get(code, STORAGE_HINTS.get(code,
            "本次分轨处理未完整结束，请保留原任务记录并复制排障信息；不要反复提交或删除记录。")))
        if compat.IS_WINDOWS and diagnostic.get("stage") == "materialize":
            result["message"] = retrieval_hint(diagnostic) or result["message"]
        if code == "PREFLIGHT_FAILED":
            result["message"] = preflight_hint(diagnostic)
            if result.get("submissionState") == "not_sent":
                result["message"] += "尚未提交分离、未因本次操作扣积分。"
        for key in DIAGNOSTIC_DETAIL_FIELDS:
            if key in diagnostic:
                result[key] = diagnostic[key]
    return result


def job_diagnostic_snapshot(record):
    """Pure whitelist projection; no identity lookups, filesystem or network."""
    if not record:
        return {"available": True, "state": "idle", "submissionState": "not_sent"}
    if not isinstance(record, dict):
        return {"available": False, "state": "unavailable"}
    state = record.get("state")
    if not isinstance(state, str) or state not in TEXT or not re.fullmatch(r"[0-9a-f]{12}", str(record.get("requestId", ""))):
        return {"available": False, "state": "unavailable"}
    submission = ("not_sent" if state == "prepared" else "unknown" if not record.get("receipt") else
                  state if state in {"ready", "failed"} else "pending")
    result = {"available": True, "state": state, "requestId": record["requestId"], "submissionState": submission}
    diagnostic = safe_diagnostic(record.get("diagnostic"))
    if diagnostic:
        code = diagnostic["code"]
        result.update(errorCode=code, message=UPSTREAM_HINTS.get(code, STORAGE_HINTS.get(code, TEXT[state])))
        for key in DIAGNOSTIC_DETAIL_FIELDS:
            if key in diagnostic:
                result[key] = diagnostic[key]
    return safe_runtime_diagnostic(result)


def safe_preflight_record(value):
    """A diagnostic only: it is never a submission fence or a source identity."""
    if (not isinstance(value, dict) or value.get("state") != "prepared"
            or not isinstance(value.get("account"), str) or not re.fullmatch(r"[0-9a-f]{64}", value["account"])
            or not isinstance(value.get("requestId"), str) or not re.fullmatch(r"[0-9a-f]{12}", value["requestId"])):
        return None
    diagnostic = safe_diagnostic(value.get("diagnostic"))
    if not diagnostic or diagnostic.get("stage") != "preflight":
        return None
    return {"state": "prepared", "account": value["account"], "requestId": value["requestId"],
            "diagnostic": diagnostic}


class StemJobs:
    # Windows：启动时本机结果校验碰上杀毒或索引短暂占用、ffmpeg 没跑完这类会自己消失的
    # 问题，只在本机重试，不连接 Suno；清单或账号对不上的不重试。测试可把间隔调成 0。
    LOCAL_RESTORE_ATTEMPTS = 3
    LOCAL_RESTORE_RETRY_SECONDS = 2.0

    def __init__(self, root, account, adapter=None, *, pacing=None):
        self.root = Path(root)
        try:
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        except OSError as error:
            raise storage_error(error) from None
        if self.root.is_symlink():
            raise ValueError("试用目录不能是符号链接")
        self.account = account  # callable returning verified account identity
        self.adapter = adapter
        self.pacing = pacing
        self._web_import_permit = set()
        self._poll_interruptions = 0  # In memory only. Restart never schedules a paid request.
        self.workspace = None
        self.retrieval = None  # (已处理条数, 总条数)，仅在取回阶段有意义
        self.local_restore = False  # Windows：正在只用本机文件校验已完成的音轨
        self._journal_unsettled = False  # Windows：已校验结果来自非 ready 的账本，校验通过后改回 ready
        self.lock = threading.RLock()
        self.record = None
        self.note = ""
        self.busy = False
        self.closed = False
        self.record_saved = True
        self.path = self.root / "task.json"
        self.preflight_path = self.root / "preflight.json"
        self.preflight_record = None
        self.preflight_saved = True
        self.preflight_ignored = False
        try:
            self._lease = compat.os_open(self.root / "owner.lock", os.O_CREAT | os.O_RDWR | compat.O_NOFOLLOW, 0o600)
        except OSError as error:
            raise storage_error(error) from None
        try:
            fcntl.flock(self._lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            os.close(self._lease)
            self._lease = None
            if error.errno not in {errno.EACCES, errno.EAGAIN}:
                raise storage_error(error) from None
            raise JobError("BUSY", "另一个伴奏测试窗口正在使用此任务目录，请回到原窗口。") from None
        try:
            if self.path.exists() or self.path.is_symlink():
                if self.path.is_symlink() or self.path.stat().st_size > 16384:
                    raise ValueError()
                record = json.loads(self.path.read_text(encoding="utf-8"))
                if (not isinstance(record, dict) or record.get("state") not in set(TEXT) - {"idle"}
                        or not UUID_RE.fullmatch(str(record.get("song", "")))
                        or not re.fullmatch(r"[0-9a-f]{64}", str(record.get("account", "")))
                        or not re.fullmatch(r"[0-9a-f]{12}", str(record.get("requestId", "")))
                        or record.get("mode", "lead_vocal") not in {"lead_vocal", "auto_split"}
                        or (record.get("receipt") is not None and not self._valid_receipt(record["receipt"], record.get("mode", "lead_vocal")))):
                    raise ValueError()
                self.record = {key: record[key] for key in ("state", "song", "account", "requestId")}
                self.record["receipt"] = record.get("receipt")
                self.record["mode"] = record.get("mode", "lead_vocal")
                # 2.8.0 起记录提交时间，界面据此显示"已等待多久"。旧账本没有这个字段；
                # 不合法的值直接丢弃，绝不因为它拒绝整个账本。
                submitted = record.get("submittedAt")
                if (isinstance(submitted, int) and not isinstance(submitted, bool)
                        and 0 < submitted <= time.time() + 86400):
                    self.record["submittedAt"] = submitted
                # Windows：自动提交开始（submit-starting）的时间，只记一次；规则同 submittedAt。
                started = record.get("startedAt")
                if (compat.IS_WINDOWS and isinstance(started, int) and not isinstance(started, bool)
                        and 0 < started <= time.time() + 86400):
                    self.record["startedAt"] = started
                if record.get("autoQueryStopped") is True:
                    self.record["autoQueryStopped"] = True
                if "webHandoff" in record:
                    web = record["webHandoff"]
                    version = web.get("version") if isinstance(web, dict) else None
                    pending_v1 = version == 1 and web.get("state") == "pending" and set(web) == {"version", "state"}
                    pending_v2 = (version == 2 and web.get("state") == "pending"
                        and set(web) == {"version", "state", "submission", "submitNonce"}
                        and web.get("submission") in {"authorized", "started", "verification", "submitted", "failed"}
                        and re.fullmatch(r"[0-9a-f]{32}", str(web.get("submitNonce", ""))))
                    adopted_v1 = (version == 1 and web.get("state") == "adopted"
                        and set(web) in ({"version", "state", "bankId"},
                            {"version", "state", "bankId", "previousJournalSha256"}))
                    if (not isinstance(web, dict) or not (pending_v1 or pending_v2 or adopted_v1)
                            or (web.get("state") == "pending" and (record.get("receipt") is not None
                                or record.get("state") != "unknown"))
                            or (web.get("state") == "adopted" and (record.get("receipt") is None
                                or not re.fullmatch(r"[0-9a-f]{64}", str(web.get("bankId", "")))
                                or web["bankId"] != self._web_bank_id(record["account"], record["song"],
                                    record.get("mode", "lead_vocal"), record["receipt"]["ids"])))
                            or ("previousJournalSha256" in web and not re.fullmatch(
                                r"[0-9a-f]{64}", str(web["previousJournalSha256"])))):
                        raise ValueError()
                    self.record["webHandoff"] = dict(web)
                restorable = {"ready"}
                if compat.IS_WINDOWS and record.get("receipt") is not None:
                    # Windows：查询失败或停止等待会把账本改成 paused 等状态，但已校验的
                    # 本机结果还在里面。重启照样只在本机完整重新校验，不连接 Suno。
                    restorable = {"ready", "paused", "pending", "preparing"}
                if record.get("state") in restorable and isinstance(record.get("localResult"), dict):
                    self.record["localResult"] = record["localResult"]
                    self.record["localResultSha256"] = record.get("localResultSha256")
                    self._journal_unsettled = record["state"] != "ready"
                diagnostic = safe_diagnostic(record.get("diagnostic"))
                if diagnostic:
                    self.record["diagnostic"] = diagnostic
                # Never generate on startup. Even 'ready' must reload its files
                # from the original receipt on explicit refresh.
                if record.get("receipt") and record["state"] == "failed":
                    # An explicitly failed, persisted upstream result is a
                    # terminal outcome, not an ambiguous interrupted request.
                    # Keep the receipt and allow the collection to archive it.
                    self.record["state"] = "failed"
                elif record.get("receipt"):
                    self.record["state"] = "paused"
                elif record["state"] != "prepared":
                    self.record["state"] = "unknown"
                    self.record.setdefault("diagnostic", {"code": "RECOVERY_UNCONFIRMED"})
        except Exception:
            self.close()
            raise JobError("STATE_INVALID", "分离任务记录无法读取。已停止提交，请保留试用目录供排查。") from None
        if not self.record:
            # Diagnostic-only evidence must never turn into a charged fence.
            # Ignore unreadable/untrusted metadata in memory, leaving its file
            # untouched; the authoritative task/source journals still fail closed.
            descriptor = None
            try:
                descriptor = compat.os_open(self.preflight_path, os.O_RDONLY | compat.O_NOFOLLOW | compat.O_NONBLOCK)
                info = os.fstat(descriptor)
                if not stat.S_ISREG(info.st_mode) or info.st_size > 4096:
                    raise ValueError()
                raw = os.read(descriptor, 4097)
                if len(raw) > 4096:
                    raise ValueError()
                self.preflight_record = safe_preflight_record(json.loads(raw))
                self.preflight_ignored = self.preflight_record is None
            except FileNotFoundError:
                pass
            except (OSError, ValueError, TypeError, UnicodeError):
                self.preflight_record = None
                self.preflight_ignored = True
            finally:
                if descriptor is not None:
                    os.close(descriptor)

    def restore_local_async(self, ffmpeg, *, keep_journal=False):
        """Verify a previously completed receipt/cache, without online I/O.

        keep_journal: the collection still holds a review fingerprint of this
        journal's bytes, so only its own refresh transaction may rewrite it. On
        Windows an unsettled (non-ready) journal is then left paused with its
        query entry, as on Mac, instead of being restored as ready in memory only.
        """
        with self.lock:
            if not self.record or not self.record.get("localResult") or self.busy:
                return
            if keep_journal and self._journal_unsettled:
                # Windows（只有 Windows 会读进非 ready 账本的本机结果）：保留待核对的任务
                # 不在本机恢复，照旧停在 paused 并留着"查询原任务"；只读查询成功后由
                # 待核对事务把账本改回 ready 并解除同曲占用，和 Mac 一样。
                return
            self._check_account()
            self.busy = True
            self.note = "正在校验本机已完成音轨，不会连接 Suno 或重新分离……"
            windows = compat.IS_WINDOWS
            if windows:
                # 界面据此显示"正在校验本机音轨 n/12"，而不是云端仍在分轨或自动查询。
                self.local_restore = True
                self.retrieval = (0, 12 if self.record.get("mode") == "auto_split" else 2)
        def counted(done, total):
            with self.lock:
                self.retrieval = (done, total)
        def restore():
            attempts = 0
            try:
                from stem_multitrack import MultiStemWorkspace, PairStemWorkspace, LABELS
                data = self.record["localResult"]
                if hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest() != self.record.get("localResultSha256"):
                    raise ValueError()
                receipt = self.record["receipt"]["ids"]
                tracks = data.get("tracks")
                auto = self.record.get("mode") == "auto_split"
                if (set(data) != {"song", "account", "mode", "tracks"}
                        or any(data.get(k) != self.record.get(k) for k in ("song", "account", "mode"))
                        or not isinstance(tracks, list) or len(tracks) != (12 if auto else 2)):
                    raise ValueError()
                ids, keys = [], []
                import math
                for index, track in enumerate(tracks):
                    if (not isinstance(track, dict) or set(track) != {"id", "key", "label", "duration", "silent"}
                            or not isinstance(track["id"], str) or not UUID_RE.fullmatch(track["id"])
                            or type(track["silent"]) is not bool
                            or isinstance(track["duration"], bool) or not isinstance(track["duration"], (int, float))
                            or not math.isfinite(track["duration"]) or not 0 < track["duration"] <= 720
                            or track["key"] != ("track-%02d" % index if auto else ("remove", "extract")[index])
                            or (track["label"] not in set(LABELS.values()) if auto
                                else track["label"] != ("伴奏-去主唱", "人声-主唱")[index])):
                        raise ValueError()
                    ids.append(track["id"])
                    keys.append(track["key"])
                if (len(set(ids)) != len(ids) or not set(ids).issubset(receipt)
                        or (auto and (ids != receipt[:12] or len({t["label"] for t in tracks}) != 12))
                        or max(t["duration"] for t in tracks) - min(t["duration"] for t in tracks) > 1):
                    raise ValueError()
                # The descriptor above is checked once: it cannot change by retrying.
                extra = {"on_track": counted} if windows else {}
                while True:
                    attempts += 1
                    try:
                        if auto:
                            workspace = MultiStemWorkspace(tracks, self.root / "audio", ffmpeg=ffmpeg, fetch=None, local_only=True, accompaniment=True, **extra)
                        else:
                            workspace = PairStemWorkspace({t["key"]: t for t in tracks}, self.root / "audio",
                                                          ffmpeg=ffmpeg, fetch=None, local_only=True, **extra)
                        break
                    except Exception as error:
                        if (not windows or attempts >= self.LOCAL_RESTORE_ATTEMPTS
                                or not self._transient_local_error(error)):
                            raise
                    time.sleep(self.LOCAL_RESTORE_RETRY_SECONDS)
                    with self.lock:
                        self.retrieval = (0, len(tracks))
                with self.lock:
                    try:
                        self._check_account()
                    except JobError as error:
                        # Windows：账号一时读不到（启动时登录助手重写令牌等）不等于换了账号。
                        # 音轨已完整校验；每个读取入口都会再核对账号，读不到时不会露出文件。
                        if not windows or error.code != "LOGIN_REQUIRED":
                            raise
                    self.workspace = workspace
                    self.record["state"] = "ready"
                    self.note = "已校验并打开本机已完成音轨；试听与导出无需再次分离。"
                    if windows and self._journal_unsettled and not keep_journal:
                        self._settle_local_journal()
            except Exception as error:
                with self.lock:
                    self.record["state"] = "paused"
                    if not windows:
                        self.note = "本机结果清单或音轨未通过完整校验，原文件保留。请连接原账号后查询原任务补齐，不要重新分离。"
                    elif isinstance(error, JobError) and error.code == "ACCOUNT_CHANGED":
                        # Windows：音轨已全部通过校验，是最后核对账号时不一致；不说成本机文件有问题。
                        self.note = str(error) + " 音轨已通过本机校验，不要重新分离。"
                    else:
                        self.note = LOCAL_RESTORE_FAILED_MESSAGE.format(
                            "，共校验 %d 次" % attempts if attempts > 1 else "")
            finally:
                with self.lock:
                    if windows:
                        self.local_restore = False
                        self.retrieval = None
                    self.busy = False
        try:
            threading.Thread(target=restore, daemon=True).start()
        except Exception:
            with self.lock:
                if windows:
                    self.local_restore = False
                    self.retrieval = None
                self.busy = False
                self.note = "本机结果校验未启动，请重新打开这条记录。原音轨保留。"

    @staticmethod
    def _transient_local_error(error):
        """Windows: a held file or an unfinished ffmpeg run can pass on its own.

        A missing, changed or unparsable cache (or a changed account) cannot.
        """
        if isinstance(error, StemError):
            return getattr(error, "transient", False) is True
        return isinstance(error, OSError) and not isinstance(error, (FileNotFoundError, NotADirectoryError))

    def _settle_local_journal(self):
        """Windows: after a full local verification, the journal says 'ready' again.

        Only the state changes, as a successful query would write it (no stale
        diagnostic); receipt, webHandoff, requestId and localResult keep their
        values. No network and no submission. A failed write leaves the earlier
        journal, which still fences the receipt; the next start settles it again.
        It runs under the job lock, so it keeps the same short sharing backoff as
        every other journal write: status polling must not wait seconds behind it.
        """
        self.record.pop("diagnostic", None)
        self.record.pop("autoQueryStopped", None)
        try:
            self._persist()
            self._journal_unsettled = False
        except JobError:
            self.record_saved = True  # os.replace did not happen; the earlier journal is intact

    def close(self):
        with self.lock:
            if self.busy:
                raise JobError("BUSY", "任务正在结束，暂不能释放任务占用；不会重复提交。")
            self.closed = True
            if self._lease is not None:
                os.close(self._lease)
                self._lease = None

    def _require_open(self):
        if self.closed:
            raise JobError("CLOSED", "此测试窗口已关闭，请重新打开；不会自动提交任务。")

    def _session(self):
        """Fail closed for legacy adapters that cannot pin account credentials."""
        if self.adapter is None:
            raise JobError("NOT_CONNECTED", "Suno 分离连接尚未就绪，请重新连接。已有任务记录会保留，不要重复分离。")
        identity = self.account()
        if not isinstance(identity, str) or not identity:
            raise JobError("LOGIN_REQUIRED", "请先连接 Suno，再操作原任务。")
        session = None
        try:
            session = self.adapter.bind_account(identity)
            if session.account_id != identity:
                raise ValueError()
        except Exception:
            close_session(session)
            raise JobError("ACCOUNT_BINDING", "无法确认本次任务的账号连接，未提交分离。请重新连接 Suno。") from None
        return session, hashlib.sha256(identity.encode()).hexdigest()

    @staticmethod
    def _valid_receipt(receipt, mode="lead_vocal"):
        return (isinstance(receipt, dict) and set(receipt) == {"ids"}
                and isinstance(receipt["ids"], list)
                and len(receipt["ids"]) in ({12, 24} if mode == "auto_split" else {2, 4})
                and all(isinstance(i, str) and UUID_RE.fullmatch(i) for i in receipt["ids"])
                and len(set(receipt["ids"])) == len(receipt["ids"]))

    @staticmethod
    def _receipt_issue(receipt, mode="lead_vocal"):
        if not isinstance(receipt, dict):
            return "not_object"
        if "ids" not in receipt:
            return "missing_ids"
        if set(receipt) != {"ids"}:
            return "unexpected_fields"
        if not isinstance(receipt["ids"], list):
            return "ids_not_list"
        if len(receipt["ids"]) not in ({12, 24} if mode == "auto_split" else {2, 4}):
            return "wrong_id_count"
        if not all(isinstance(i, str) and UUID_RE.fullmatch(i) for i in receipt["ids"]):
            return "invalid_id"
        return "duplicate_id"

    def _result_pair(self, clips, receipt):
        if len(receipt["ids"]) == 2:
            if self.record.get("webHandoff"):
                self._verify_web_pair(clips, self.record["song"])
            return validate_pair(clips, receipt["ids"])
        # Some official responses contain two alternative pairs. Never pair by
        # list position/title/recency: require reciprocal complement metadata.
        by_id = {c["id"]: c for c in clips}
        pairs, covered = [], set()
        for sid in receipt["ids"]:
            if sid in covered:
                continue
            clip = by_id[sid]
            meta = clip.get("metadata", {})
            other = by_id.get(meta.get("complement_of_id"))
            if not other or other["id"] in covered:
                raise JobError("RESULT_MISMATCH", "Suno 音轨配对关系不完整，请查询原任务，不要重新分离。")
            om = other.get("metadata", {})
            if (om.get("complement_of_id") != sid
                    or meta.get("stem_from_id") != self.record["song"]
                    or om.get("stem_from_id") != self.record["song"]):
                raise JobError("RESULT_MISMATCH", "Suno 音轨来源或配对关系不一致，已停止取回。")
            pairs.append(validate_pair([clip, other], [sid, other["id"]]))
            covered.update((sid, other["id"]))
        return pairs[0]  # first receipt pair, stable even if feed order changes

    def _support(self, state):
        record = self.record or self.preflight_record
        diagnostic = safe_diagnostic(record.get("diagnostic")) if record else None
        if not diagnostic:
            return {}
        # Deliberately exclude even valid song/track IDs and account hashes.
        lines = ["风聆Studio 伴奏本地测试排障信息", "模块：制作伴奏（未发布）",
                 "状态：" + state, "错误代码：" + diagnostic["code"],
                 "请求编号：" + record["requestId"],
                 "任务记录保存：" + ("已确认" if (self.record_saved if self.record else self.preflight_saved) else "未确认；请保留当前窗口"),
                 "自动重新提交：禁止"]
        if diagnostic.get("receiptIssue"):
            lines.append("回执结构：" + diagnostic["receiptIssue"])
        if diagnostic.get("preflightStep"):
            lines.append("预检步骤：" + PREFLIGHT_STEPS[diagnostic["preflightStep"]])
        if "verifiedTracks" in diagnostic:
            done, total = diagnostic["verifiedTracks"], diagnostic["expectedTracks"]
            lines.append(f"已校验音轨：{done}/{total}，中断于第 {done + 1} 轨")
        for key, label in (("stage", "失败阶段："), ("errorTime", "错误时间："),
                           ("httpStatus", "上游 HTTP 状态："), ("upstreamCode", "上游错误分类：")):
            if diagnostic.get(key):
                lines.append(label + str(diagnostic[key]))
        return {"errorCode": diagnostic["code"], "supportText": "\n".join(lines),
                **{key: diagnostic[key] for key in DIAGNOSTIC_DETAIL_FIELDS if key in diagnostic}}

    def diagnostic_snapshot(self):
        with self.lock:
            return job_diagnostic_snapshot(self.record or self.preflight_record)

    def _persist_preflight(self, identity, diagnostic):
        self.preflight_record = safe_preflight_record({"state": "prepared", "account": identity,
            "requestId": secrets.token_hex(6), "diagnostic": diagnostic})
        if self.preflight_record is None:
            return
        self.preflight_saved = False
        if self.preflight_ignored:
            return  # Keep the untrusted file unchanged; retain new evidence in memory.
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.root, delete=False) as out:
                temporary = Path(out.name)
                os.chmod(temporary, 0o600)
                json.dump(self.preflight_record, out)
                out.flush()
                os.fsync(out.fileno())
            os.replace(temporary, self.preflight_path)
            compat.fsync_directory(self.root)
            self.preflight_saved = True
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass

    def clear_preflight(self):
        """Retire only the no-submit diagnostic before a different input starts."""
        with self.lock:
            if self.preflight_ignored:
                self.preflight_record = None
                self.preflight_saved = False
                return  # Untrusted metadata cannot prevent accepting another input.
            try:
                if self.preflight_path.exists() or self.preflight_path.is_symlink():
                    self.preflight_path.unlink()
                    compat.fsync_directory(self.root)
            except OSError:
                self.preflight_ignored = True  # Observational cleanup is not a submission gate.
            self.preflight_record = None
            self.preflight_saved = not self.preflight_ignored

    def _identity(self):
        identity = self.account()
        if not isinstance(identity, str) or not identity:
            raise JobError("LOGIN_REQUIRED", "请先连接 Suno，再开始分离。")
        return hashlib.sha256(identity.encode()).hexdigest()

    def _check_account(self):
        identity = self._identity()
        if self.record and self.record["account"] != identity:
            raise JobError("ACCOUNT_CHANGED", "当前 Suno 账号不是提交任务时的账号，请切回原账号后查询。")
        return identity

    def _persist(self):
        temporary = None
        self.record_saved = False
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.root, delete=False) as out:
                temporary = Path(out.name)
                os.chmod(temporary, 0o600)
                json.dump(self.record, out, ensure_ascii=False)
                out.flush()
                os.fsync(out.fileno())
            # Windows：付费提交前持锁写账本，只做很短的退避（见 platform_compat）；Mac 只替换一次。
            compat.replace_retrying_sharing(temporary, self.path)
            compat.fsync_directory(self.root)
            self.record_saved = True
        except OSError:
            raise JobError("STATE_FAILED", "无法保存分离任务记录。请检查磁盘空间和权限，不要重新提交。") from None
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass  # Cleanup must not mask the actual durable-write outcome.

    def snapshot(self):
        with self.lock:
            state = self.record["state"] if self.record else "idle"
            diagnostic_record = self.record or self.preflight_record
            diagnostic = safe_diagnostic(diagnostic_record.get("diagnostic")) if diagnostic_record else None
            message = INVALID_RECEIPT_MESSAGE if state == "unknown" and diagnostic and diagnostic["code"] == "INVALID_RECEIPT" else TEXT[state]
            result_hint = (retrieval_hint(diagnostic) if compat.IS_WINDOWS and state == "paused"
                           and diagnostic and diagnostic.get("stage") == "materialize" else "")
            if result_hint:
                message = result_hint
            elif diagnostic and diagnostic["code"] in UPSTREAM_HINTS and state not in {"preparing", "ready"}:
                message = UPSTREAM_HINTS[diagnostic["code"]] + " 已有任务记录保留，请查询原任务，不要重新分离。"
            elif diagnostic and diagnostic["code"] in STORAGE_HINTS:
                message = STORAGE_HINTS[diagnostic["code"]]
            if not self.record and diagnostic:
                message = preflight_hint(diagnostic) + " " + TEXT["prepared"]
            base = {"ok": True, "state": state, "message": self.note or message,
                    "canSubmit": self.adapter is not None and (self.record is None or state == "prepared") and not self.busy and not self.closed,
                    "canRefresh": self.adapter is not None and bool(self.record and self.record.get("receipt")) and not self.busy and not self.closed,
                    "busy": self.busy, "trial": True, "canPause": state == "pending" and not self.busy}
            base.update(self._support(state))
            if self.record and isinstance(self.record.get("submittedAt"), int):
                base["submittedAt"] = self.record["submittedAt"]
            if self.record and isinstance(self.record.get("startedAt"), int):
                base["startedAt"] = self.record["startedAt"]
            if state == "preparing" and self.retrieval:
                base["retrievedTracks"], base["totalTracks"] = self.retrieval
            if self.local_restore:
                # Windows：只在本机校验已完成的音轨，不是云端仍在分轨或自动查询。
                base["localRestore"] = True
                if self.retrieval:
                    base["retrievedTracks"], base["totalTracks"] = self.retrieval
            if diagnostic_record:
                base["requestId"] = diagnostic_record["requestId"]
                base["submissionState"] = "not_sent" if not self.record or state == "prepared" else job_diagnostic_snapshot(self.record)["submissionState"]
            if self.record:
                base["mode"] = self.record.get("mode", "lead_vocal")
                if self.record.get("webHandoff", {}).get("state") == "pending":
                    web = self.record["webHandoff"]
                    base.update(webHandoffPending=True, webSourceId=self.record["song"], canSubmit=False,
                                webSubmission=web.get("submission", "manual"),
                                message=("这首歌的官网分轨任务已保留。"
                                    if web.get("version") == 2 else
                                    "请在 Suno 官网完成这首歌的分轨；如有网页验证，请手动完成。随后回到风聆读取官网结果。风聆不会再次发起分离。"))
                elif self.record.get("webHandoff", {}).get("state") == "adopted":
                    base["webHandoffAdopted"] = True
            if self.closed:
                base.update(canPause=False, message="此测试窗口已关闭，请重新打开。")
            elif self.adapter is None:
                base["message"] = ((base["message"] + " ") if self.record else "") + "Suno 分离连接尚未就绪，提交和查询暂不可用。已有任务记录会保留，请勿重复分离。"
            if self.record and state != "prepared":
                base["requestId"] = self.record["requestId"]
                try:
                    self._check_account()
                except JobError as error:
                    base.update(state="account_required", message=str(error), canRefresh=False, canPause=False)
                    return base
            if state == "ready" and self.workspace:
                base.update(self.workspace.snapshot())
                base.update(canSubmit=False, canRefresh=False)
            if self.pacing:
                base.update(self.pacing.snapshot())
                base["canEditSong"] = base["canSubmit"]
                base["canQueryTask"] = base["canRefresh"]
                if (state == "pending" and self._poll_interruptions and diagnostic
                        and diagnostic.get("stage") == "query" and not self.busy):
                    base["retryingResultRead"] = self._poll_interruptions
                    base["message"] = "连接暂时中断，稍后会自动查询原任务。不会重新分轨。"
                base["autoQuery"] = bool(base["canRefresh"] and not (self.record or {}).get("autoQueryStopped") and (state == "pending" or
                    state == "paused" and diagnostic and diagnostic["code"] == "SUNO_RATE_LIMIT"))
                base["canPause"] = base["canPause"] or base["autoQuery"]
                if base["submitCooldownSeconds"]:
                    base["canSubmit"] = False
                if base["queryCooldownSeconds"]:
                    base["canRefresh"] = False
            return base

    @staticmethod
    def _web_bank_id(account, sid, mode, ids):
        # Suno 返回同一批音轨时顺序可能波动；批次身份只由
        # 已验证的 ID 集合决定，避免同一结果被误认为新批次。
        canonical_ids = sorted(ids)
        return hashlib.sha256(json.dumps([account, sid, mode, canonical_ids],
            separators=(",", ":")).encode()).hexdigest()

    def _pending_web_journal_digest(self):
        """Link an adopted receipt to the exact prior durable uncertainty fence."""
        descriptor = None
        try:
            descriptor = compat.os_open(self.path, os.O_RDONLY | compat.O_NOFOLLOW | compat.O_NONBLOCK)
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_size > 16384:
                raise ValueError()
            raw = os.read(descriptor, 16385)
            if len(raw) > 16384 or json.loads(raw) != self.record:
                raise ValueError()
            return hashlib.sha256(raw).hexdigest()
        except (OSError, ValueError, TypeError, UnicodeError):
            raise JobError("STATE_INVALID", "原官网协作账本无法确认，已停止收养结果；请保留记录。") from None
        finally:
            if descriptor is not None:
                os.close(descriptor)

    @staticmethod
    def _verify_web_pair(clips, sid):
        """Public clip readability is not proof of a common source or pair."""
        if not isinstance(clips, list) or len(clips) != 2:
            raise StemError("INVALID_RESULT")
        for index, clip in enumerate(clips):
            meta = clip.get("metadata") if isinstance(clip, dict) else None
            other = clips[1 - index]
            if (not isinstance(meta, dict) or not isinstance(other, dict)
                    or meta.get("stem_from_id") != sid
                    or meta.get("complement_of_id") != other.get("id")):
                raise StemError("INVALID_RESULT")

    def _web_pending(self):
        self._require_open()
        self._check_account()
        web = self.record.get("webHandoff") if self.record else None
        if (not self.record or self.record.get("state") != "unknown"
                or self.record.get("receipt") is not None
                or not isinstance(web, dict) or web.get("state") != "pending"
                or web.get("version") not in {1, 2}):
            raise JobError("WEB_HANDOFF_REQUIRED", "当前任务不是官网协作任务，不能用其他回执替换已有任务。")

    def prepare_web_handoff(self, url, *, mode="lead_vocal", auto_submit=False, confirmed=False):
        """Durably fence the exact source before opening its official page."""
        if not isinstance(mode, str) or mode not in {"lead_vocal", "auto_split"}:
            raise JobError("INVALID_MODE", "请选择有效的分轨方式。")
        if auto_submit is True and confirmed is not True:
            raise JobError("CONFIRM_COST", "请先确认本次官网分轨可能按 Suno 规则消耗积分。")
        sid = song_id(url)
        session = None
        with self.lock:
            self._require_open()
            if self.busy:
                raise JobError("BUSY", "分轨任务正在处理，请稍后再试。")
            if self.record and self.record.get("webHandoff", {}).get("state") == "pending":
                self._web_pending()
                if self.record["song"] != sid or self.record["mode"] != mode:
                    raise JobError("BUSY", "请先完成原官网协作任务，不能替换歌曲或分轨方式。")
                web = self.record["webHandoff"]
                if compat.IS_WINDOWS and auto_submit is not True and web.get("submission") == "authorized":
                    # No helper has received the durable Extract fence yet.
                    # Persist manual mode before offering the page to an older
                    # helper. A future upgrade cannot prove it was never used.
                    self.record["webHandoff"] = {"version": 1, "state": "pending"}
                    try:
                        self._persist()
                    except Exception:
                        self.record["webHandoff"] = web
                        raise
                if not compat.IS_WINDOWS and auto_submit is True and web.get("version") == 1:
                    if self.pacing:
                        self.pacing.reserve_submit(self.record["requestId"])
                    self.record["webHandoff"] = {"version": 2, "state": "pending",
                        "submission": "authorized", "submitNonce": secrets.token_hex(16)}
                    self._persist()
                if not self.record_saved:
                    self._persist()
                web = self.record["webHandoff"]
                result = {"songId": sid, "mode": mode, "url": "https://suno.com/song/" + sid}
                if web.get("version") == 2:
                    result.update(webAutomation="submit" if web.get("submission") == "authorized" else "monitor",
                                  submitNonce=web["submitNonce"])
                return result
            if self.record and self.record.get("state") != "prepared":
                raise JobError("BUSY", "已有分离任务或结果未明记录，不能再次发起官网分轨。")
            if self.pacing:
                self.pacing.check_submit()
            self.busy = True
        try:
            session, identity = self._session()
            try:
                session.verify_web_source(sid, deadline=time.monotonic() + 18.0)
            except JobError as exc:
                if compat.IS_WINDOWS and exc.code in {"SUNO_TLS", "SUNO_TIMEOUT", "SUNO_NETWORK"}:
                    cause = "安全连接中断或证书校验未通过" if exc.code == "SUNO_TLS" else "网络中断或超时"
                    raise JobError(exc.code, f"核对歌曲时{cause}。本次尚未通知助手提交分轨。请检查网络后再试。",
                                   http_status=exc.http_status, preflight_step="song_lookup") from None
                raise
            with self.lock:
                if self._identity() != identity:
                    raise JobError("ACCOUNT_CHANGED", "Suno 账号已变化，本次未打开官网分轨。")
                web = ({"version": 2, "state": "pending", "submission": "authorized",
                        "submitNonce": secrets.token_hex(16)} if auto_submit is True
                    else {"version": 1, "state": "pending"})
                self.record = {"state": "unknown", "song": sid, "account": identity,
                    "requestId": secrets.token_hex(6), "receipt": None, "mode": mode,
                    "webHandoff": web,
                    "diagnostic": {"code": "WEB_HANDOFF_PENDING", "stage": "query", "errorTime": error_time()}}
                self._persist()
                if self.pacing and auto_submit is True:
                    self.pacing.reserve_submit(self.record["requestId"])
                self.preflight_record = None
                self.note = ""
                result = {"songId": sid, "mode": mode, "url": "https://suno.com/song/" + sid}
                if auto_submit is True:
                    result.update(webAutomation="submit", submitNonce=web["submitNonce"])
                return result
        except Exception as error:
            if self.pacing:
                self.pacing.limited(error)
            raise
        finally:
            close_session(session)
            with self.lock:
                self.busy = False

    def web_submission_event(self, kind):
        """Persist the one-shot official-page submission state before/after the click."""
        transitions = {
            "submit-starting": ({"authorized"}, "started"),
            "verification-required": ({"started", "verification"}, "verification"),
            # The page may report a transient click failure and then deliver a
            # definitive success event.  Allow only this forward correction;
            # never turn a confirmed submission back into failed/started.
            "submitted": ({"started", "verification", "failed", "submitted"}, "submitted"),
            "submit-failed": ({"started", "verification", "failed"}, "failed"),
        }
        if kind not in transitions:
            raise JobError("WEB_EVENT_INVALID", "官网分轨状态无效，已停止自动操作。")
        with self.lock:
            self._web_pending()
            web = self.record["webHandoff"]
            if web.get("version") != 2:
                raise JobError("WEB_EVENT_INVALID", "当前任务没有授权自动提交，已停止自动操作。")
            allowed, target = transitions[kind]
            current = web.get("submission")
            # A successful submit-starting ACK allows one Extract click. A
            # reopened command may have raced with the first ACK, so even an
            # already-started journal must reject a second authorization.
            if current == target and kind != "submit-starting":
                return self.snapshot()
            if current not in allowed:
                raise JobError("WEB_EVENT_INVALID", "官网分轨状态顺序异常，已停止自动操作以避免重复扣积分。")
            if kind == "submit-starting" and self.pacing:
                self.pacing.reserve_submit(self.record["requestId"], renew=True)
            web["submission"] = target
            stamped = target == "submitted" and "submittedAt" not in self.record
            if stamped:
                # 只记一次。认"这次新生成的结果"要靠它，重启后浏览器助手的内存状态没了也还在。
                self.record["submittedAt"] = int(time.time())
            # Windows：0.7.8 助手点过 Extract 后不回报 submitted，账本停在 started；
            # 开始提交的时间是认出"这次结果"的唯一锚点。顶层字段，不放进 webHandoff。
            began = compat.IS_WINDOWS and kind == "submit-starting" and "startedAt" not in self.record
            if began:
                self.record["startedAt"] = int(time.time())
            try:
                self._persist()
            except Exception:
                # Do not let an in-memory transition make a retry appear
                # durable after a failed journal write.
                web["submission"] = current
                if stamped:
                    del self.record["submittedAt"]
                if began:
                    del self.record["startedAt"]
                raise
            return self.snapshot()

    def _read_web_banks(self, session):
        raw = session.web_result_banks(self.record["song"])
        if not isinstance(raw, list) or len(raw) > 20:
            raise JobError("WEB_RESULT_LIMIT", "官网分轨清单超出本地验证上限，未导入。")
        banks, seen = [], set()
        mode, sid = self.record["mode"], self.record["song"]
        for clips in raw:
            if not isinstance(clips, list) or len(clips) > 24:
                raise JobError("SUNO_RESPONSE", "官网分轨分组无法识别，未导入。")
            # Unsupported/custom/in-progress pages are not combined or guessed.
            if len(clips) != (12 if mode == "auto_split" else 2):
                continue
            ids = [clip.get("id") if isinstance(clip, dict) else None for clip in clips]
            try:
                if mode == "auto_split":
                    from stem_multitrack import validate_tracks
                    validate_tracks(clips, ids, sid)
                else:
                    self._verify_web_pair(clips, sid)
                    validate_pair(clips, ids)
            except (StemError, TypeError, ValueError):
                continue
            bank_id = self._web_bank_id(self.record["account"], sid, mode, ids)
            if bank_id in seen:
                continue
            seen.add(bank_id)
            times = [clip.get("created_at") for clip in clips]
            # Optional display-only timestamp; never establishes batch identity.
            valid_times = [v for v in times if isinstance(v, str) and re.fullmatch(
                r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})", v)]
            banks.append({"bankId": bank_id, "mode": mode, "count": len(ids),
                          "createdAt": max(valid_times) if len(valid_times) == len(clips) else "",
                          "receipt": {"ids": ids},
                          # Internal, read-only result rows.  They may contain
                          # short-lived signed media URLs, so callers must not
                          # expose or persist this field.  list_web_results()
                          # below intentionally returns a strict allowlist.
                          "clips": clips})
        return banks

    def list_web_results(self):
        session = None
        with self.lock:
            self._web_pending()
            if self.busy:
                raise JobError("BUSY", "正在读取官网分轨，请稍候。")
            if self.pacing:
                self.pacing.reserve_query()
            self.busy = True
        try:
            session, identity = self._session()
            banks = self._read_web_banks(session)
            if self.pacing:
                self.pacing.queried()
                self._web_import_permit = {bank["bankId"] for bank in banks}
            with self.lock:
                self._web_pending()
                if identity != self.record["account"]:
                    raise JobError("ACCOUNT_CHANGED", "请连接原 Suno 账号后读取结果。")
                return {"banks": [{k: bank[k] for k in ("bankId", "mode", "count", "createdAt")} for bank in banks]}
        except Exception as error:
            if self.pacing:
                self.pacing.limited(error)
            raise
        finally:
            close_session(session)
            with self.lock:
                self.busy = False

    def import_web_result(self, bank_id):
        if not isinstance(bank_id, str) or not re.fullmatch(r"[0-9a-f]{64}", bank_id):
            raise JobError("WEB_RESULT_STALE", "请选择刚刚读取并确认的官网分轨结果。")
        session = None
        with self.lock:
            self._require_open()
            self._check_account()
            web = self.record.get("webHandoff", {}) if self.record else {}
            if web.get("state") == "adopted" and web.get("bankId") == bank_id:
                if not self.record_saved:
                    self._persist()
                return self.snapshot()  # duplicate UI delivery never resubmits
            self._web_pending()
            if self.busy:
                raise JobError("BUSY", "正在读取官网分轨，请稍候。")
            # Import is the bounded second half of a result-list transaction.
            # It still respects upstream 429, but need not wait twice for the
            # ordinary query interval. Adoption makes duplicate imports inert.
            if self.pacing and self.pacing.snapshot()["rateLimitSeconds"]:
                self.pacing.check_query()
            if self.pacing:
                if bank_id in self._web_import_permit:
                    self._web_import_permit.clear()  # one bounded continuation
                else:
                    self.pacing.reserve_query()
            self.busy = True
        try:
            session, identity = self._session()
            banks = self._read_web_banks(session)
            selected = next((bank for bank in banks if bank["bankId"] == bank_id), None)
            if selected is None:
                raise JobError("WEB_RESULT_STALE", "这组官网结果已变化或尚未完整就绪，请重新读取后选择。不会重新分离。")
            with self.lock:
                self._web_pending()
                if identity != self.record["account"]:
                    raise JobError("ACCOUNT_CHANGED", "Suno 账号已变化，未导入结果。")
                previous = self._pending_web_journal_digest()
                self.record.update(state="pending", receipt=selected["receipt"],
                    webHandoff={"version": 1, "state": "adopted", "bankId": bank_id,
                                "previousJournalSha256": previous})
                self.record.pop("diagnostic", None)
                self._persist()
                self.note = ""
        except Exception as error:
            if self.pacing:
                self.pacing.limited(error)
            raise
        finally:
            close_session(session)
            with self.lock:
                self.busy = False
        if self.pacing and self.pacing.snapshot()["queryCooldownSeconds"]:
            return self.snapshot()
        return self.refresh_async()

    def start(self, url, *, confirmed=False, mode="lead_vocal"):
        session = None
        if not isinstance(mode, str) or mode not in {"lead_vocal", "auto_split"}:
            raise JobError("INVALID_MODE", "请选择有效的分轨方式。")
        with self.lock:
            self._require_open()
            if self.busy or (self.record and self.record["state"] != "prepared"):
                raise JobError("BUSY", "本测试窗口已有任务，请先查询原任务，避免重复扣费。")
            if self.adapter is None:
                raise JobError("NOT_CONNECTED", "真实分离连接尚未准备好，不能提交。")
            if confirmed is not True:
                raise JobError("CONFIRM_COST", "请先确认本次分离会按 Suno 规则消耗积分。")
            if self.pacing:
                self.pacing.check_submit()
            sid = song_id(url)
            self.busy = True
            self.note = ""
            identity = None
            preparation_diagnostic = None
            try:
                session, identity = self._session()
                try:
                    session.preflight(sid)  # read-only; pinned to this account
                except Exception as error:
                    if self.pacing:
                        self.pacing.limited(error)
                    upstream_code = getattr(error, "code", None)
                    preparation_diagnostic = safe_diagnostic({"code": "PREFLIGHT_FAILED", "stage": "preflight",
                        "errorTime": error_time(), "upstreamCode": upstream_code,
                        "httpStatus": getattr(error, "http_status", None),
                        "preflightStep": getattr(error, "preflight_step", None)})
                    hint = preflight_hint(preparation_diagnostic)
                    raise JobError("PREFLIGHT_FAILED", hint + "尚未提交分离、未因本次操作扣积分。") from None
                if identity != self._identity():
                    raise JobError("ACCOUNT_CHANGED", "账号已变化，未提交，请重新连接。")
                self.record = {"state": "prepared", "song": sid, "account": identity,
                               "requestId": secrets.token_hex(6), "receipt": None, "mode": mode}
                self.preflight_record = None
                self._persist()
                self.record["state"] = "submitting"
                self._persist()  # durable uncertainty fence precedes charged call
                if identity != self._identity():
                    raise JobError("ACCOUNT_CHANGED", "账号已变化，本次未提交，请重新连接后再试。")
                if self.pacing:
                    self.pacing.reserve_submit(self.record["requestId"])
            except Exception as error:
                close_session(session)
                if self.record is None and identity:
                    diagnostic = preparation_diagnostic or {"code": "PREPARE_NOT_SENT", "stage": "preflight", "errorTime": error_time()}
                    try:
                        self._persist_preflight(identity, diagnostic)
                    except OSError:
                        self.preflight_saved = False
                # No charged call was attempted. Never delete a possibly durable
                # fence: write an explicit not-sent state, or preserve evidence.
                if self.record and self.record["state"] in {"prepared", "submitting"}:
                    self.record["state"] = "prepared"
                    self.record["diagnostic"] = preparation_diagnostic or {"code": "PREPARE_WRITE_FAILED" if isinstance(error, JobError) and error.code == "STATE_FAILED" else "PREPARE_NOT_SENT",
                        "stage": "preflight", "errorTime": error_time()}
                    try:
                        self._persist()
                    except JobError:
                        self.record_saved = False
                        self.record["diagnostic"] = {"code": "PREPARE_RECOVERY_UNSAVED"}
                self.note = (str(error) if isinstance(error, JobError) and error.code != "STATE_FAILED"
                             else "无法保存本地任务记录。本次尚未提交到 Suno，未因本次操作扣积分。请检查磁盘空间和权限后再试。")
                if not self.record and not self.preflight_saved:
                    self.note += " 本次未发送，但排障信息未能保存；请保留当前窗口并复制排障信息。"
                if self.record and not self.record_saved:
                    self.note += " 未发送状态也未能保存，请先保留当前窗口并复制排障信息。若重启后提示提交结果不明，请先核对 Suno 原账号记录，不要删除记录强行重试。"
                self.busy = False
                if isinstance(error, JobError):
                    raise JobError(error.code, self.note) from None
                raise JobError("PREPARATION_FAILED", self.note) from None
        try:
            receipt = session.submit(sid, mode=mode) if mode == "auto_split" else session.submit(sid)
            if not self._valid_receipt(receipt, mode):
                with self.lock:
                    self.record["diagnostic"] = {"code": "INVALID_RECEIPT", "receiptIssue": self._receipt_issue(receipt, mode)}
                raise ValueError("unconfirmed receipt")
            with self.lock:
                self.record.update(state="pending", receipt=receipt, submittedAt=int(time.time()))
                self._persist()
        except Exception as error:
            if self.pacing:
                self.pacing.limited(error)
            with self.lock:
                self.record["state"] = "paused" if self.record.get("receipt") else "unknown"
                self.record.setdefault("diagnostic", {"code": "RECEIPT_SAVE_FAILED" if self.record.get("receipt") else "SUBMISSION_UNKNOWN"})
                self.record["diagnostic"].update(stage="submit", errorTime=error_time())
                upstream_code = getattr(error, "code", None)
                if isinstance(upstream_code, str) and upstream_code in UPSTREAM_HINTS:
                    self.record["diagnostic"].update(upstreamCode=upstream_code,
                                                     httpStatus=getattr(error, "http_status", None))
                self.record["diagnostic"] = safe_diagnostic(self.record["diagnostic"])
                if self.record["diagnostic"]["code"] == "INVALID_RECEIPT":
                    self.note = INVALID_RECEIPT_MESSAGE
                elif isinstance(upstream_code, str) and upstream_code in UPSTREAM_HINTS:
                    self.note = UPSTREAM_HINTS[upstream_code] + " 本次未取得有效分离回执；请先核对 Suno 记录，不会自动再次提交。"
                try:
                    self._persist()
                except JobError:
                    self.record_saved = False  # original fence remains durable
                if not self.record_saved:
                    self.note = (self.note or TEXT[self.record["state"]]) + " 最新排障信息未能保存，请保留当前窗口并复制排障信息；不要重新分离。"
            if self.record.get("receipt"):
                raise JobError("RECEIPT_SAVE_FAILED", "Suno 已返回任务回执，但本地保存未完成。请勿重新分离；修复磁盘问题后查询原任务。") from None
            raise JobError("SUBMISSION_UNKNOWN", self.note or TEXT["unknown"]) from None
        finally:
            close_session(session)
            with self.lock:
                self.busy = False
        return self.snapshot()

    def _begin_refresh(self):
        with self.lock:
            self._require_open()
            self._check_account()
            if self.busy:
                return None
            if self.adapter is None:
                raise JobError("NOT_CONNECTED", "Suno 分离连接尚未就绪，任务记录已保留。请重新连接后查询，不要重复分离。")
            if not self.record or not self.record.get("receipt"):
                raise JobError("NO_RECEIPT", "没有可查询的分离回执，请在 Suno 官方页面核对，不要重复提交。")
            if self.record["state"] == "ready" and self.workspace:
                return None
            if self.pacing:
                self.pacing.reserve_query()
            self.busy = True
            self.note = ""
            self.record.pop("autoQueryStopped", None)
            return self.record["receipt"]

    def refresh_async(self):
        # Reserve the worker before returning so rapid clicks cannot fork work.
        with self.lock:
            receipt = self._begin_refresh()
            if receipt is not None:
                try:
                    threading.Thread(target=self._refresh, args=(receipt,), daemon=True).start()
                except Exception:
                    self.busy = False
                    raise JobError("BUSY", "无法启动查询，请稍后再试。不会重新分离。") from None
            return self.snapshot()

    def refresh(self):
        receipt = self._begin_refresh()
        return self._refresh(receipt) if receipt is not None else self.snapshot()

    def _refresh(self, receipt):
        session = None
        stage = "query"
        retry_delay = 0
        try:
            session, identity = self._session()
            if identity != self.record["account"]:
                raise JobError("ACCOUNT_CHANGED", "请切回提交任务时的 Suno 账号后查询。")
            web = self.record.get("webHandoff", {}) if self.record else {}
            if web.get("state") == "adopted":
                # An adopted official-page task must be recovered from the
                # exact verified result bank, not the generic feed.  The stem
                # page carries the completed media URLs used by Fengling's
                # downloader; the generic feed can omit them and must not make
                # us fall back to Suno's separate download-allowance endpoint.
                banks = self._read_web_banks(session)
                selected_bank = next((bank for bank in banks
                                      if bank["bankId"] == web.get("bankId")), None)
                if selected_bank is None or selected_bank["receipt"] != receipt:
                    raise JobError("WEB_RESULT_STALE", "原官网分轨结果已变化或暂时不可读取，请稍后查询原任务。不会重新分离。")
                clips = selected_bank["clips"]
            else:
                try:
                    clips = session.poll(receipt)  # read only; account-pinned
                except JobError as exc:
                    # Only the exact receipt lookup. Never retry an ambiguous
                    # submit, certificate failure, HTTP response or web action.
                    if (compat.IS_WINDOWS and self.pacing and self._poll_interruptions < 2
                            and exc.http_status is None and (exc.code == "SUNO_TIMEOUT"
                            or (exc.code == "SUNO_TLS" and getattr(exc, "transient_tls_eof", False)))):
                        retry_delay = (30, 60)[self._poll_interruptions]
                    raise
                self._poll_interruptions = 0
            # The bank may be readable while its media host is still limiting
            # downloads. Do not reset repeated-429 backoff on a bank read alone.
            previous = self.record.get("diagnostic") or {}
            media_limited = (compat.IS_WINDOWS and previous.get("stage") == "materialize"
                             and previous.get("code") == "SUNO_RATE_LIMIT")
            if self.pacing and not media_limited:
                self.pacing.queried()
            with self.lock:
                self._check_account()
                auto = self.record.get("mode") == "auto_split"
                if (not isinstance(clips, list) or any(not isinstance(c, dict) or not isinstance(c.get("id"), str) for c in clips)
                        or len({c["id"] for c in clips}) != len(clips)
                        or not {c["id"] for c in clips}.issubset(receipt["ids"])
                        or (not auto and len(clips) != len(receipt["ids"]))):
                    raise JobError("RESULT_MISMATCH", "返回的音轨不属于本次任务，已停止读取，请稍后查询。")
                self.record.pop("diagnostic", None)
                selected = clips
                if auto:
                    first_ids = set(receipt["ids"][:12])
                    selected = [c for c in clips if c["id"] in first_ids]
                if any(c.get("status") in {"error", "failed"} for c in selected):
                    self.record["state"] = "failed"
                elif (auto and len(selected) != 12) or not all(c.get("status") == "complete" for c in selected):
                    self.record["state"] = "pending"
                else:
                    if self.record.get("mode") == "auto_split":
                        from stem_multitrack import validate_tracks
                        pair = validate_tracks(clips, receipt["ids"], self.record["song"])
                    else:
                        pair = self._result_pair(clips, receipt)
                    # The authenticated result feed may already expose the
                    # completed track audio. Preserve it only in this in-memory
                    # materialization object so the Fengling downloader can
                    # fetch the exact receipt without consuming Suno's separate
                    # official-download allowance. Signed URLs are never
                    # written to the task journal or customer diagnostics.
                    by_id = {clip["id"]: clip for clip in clips}
                    rows = pair if isinstance(pair, list) else pair.values()
                    for row in rows:
                        source = by_id.get(row["id"], {})
                        audio_url = source.get("audio_url")
                        if isinstance(audio_url, str) and audio_url:
                            row["audio_url"] = audio_url
                        media_urls = source.get("media_urls")
                        if isinstance(media_urls, list):
                            row["media_urls"] = media_urls
                    self.record["state"] = "preparing"
                    self._persist()
            if self.record["state"] == "preparing":
                stage = "materialize"
                def counted(done, total):
                    with self.lock:
                        self.retrieval = (done, total)
                with self.lock:
                    self.retrieval = (0, 12 if self.record.get("mode") == "auto_split" else 2)
                if self.record.get("mode") == "auto_split":
                    workspace = session.materialize_tracks(pair, self.root / "audio", on_track=counted)
                else:
                    workspace = session.materialize(clips, pair, self.root / "audio", on_track=counted)
                if self.pacing and media_limited:
                    self.pacing.queried()
                with self.lock:
                    self._check_account()
                    self.workspace = workspace
                    self.record["state"] = "ready"
                    tracks = getattr(workspace, "_source_tracks", None)
                    if isinstance(tracks, list):
                        self.record["localResult"] = {
                            "song": self.record["song"], "account": self.record["account"],
                            "mode": self.record.get("mode", "lead_vocal"),
                            "tracks": [{"id": track["id"], "key": track.get("key", "track-%02d" % index),
                                        "label": track["label"], "duration": track["duration"], "silent": track["silent"]}
                                       for index, track in enumerate(tracks)]}
                        self.record["localResultSha256"] = hashlib.sha256(json.dumps(
                            self.record["localResult"], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            with self.lock:
                self.record.pop("diagnostic", None)
                self._persist()
        except Exception as error:
            if self.pacing:
                try:
                    self.pacing.limited(error)
                except JobError:
                    pass  # In-memory deadline remains; keep the original task evidence.
            with self.lock:
                self.record["state"] = "paused"
                self.record["diagnostic"] = {"code": "QUERY_FAILED"}
                self.note = str(error) if isinstance(error, JobError) else "本次查询或文件校验未完成，请稍后再查询原任务。不会重新分离或扣费。"
                if (compat.IS_WINDOWS and stage == "materialize" and isinstance(error, JobError)
                        and (error.code in RESULT_HINTS or error.code == "SUNO_RATE_LIMIT")):
                    self.record["diagnostic"] = {"code": error.code}
                    self.note = ""  # Rebuild the same safe progress message on restart.
                    if error.code == "SUNO_RATE_LIMIT":
                        self.record["autoQueryStopped"] = True
                elif isinstance(error, JobError) and error.code in UPSTREAM_HINTS:
                    self.note = UPSTREAM_HINTS[error.code] + " 已有任务记录保留，请查询原任务，不要重新分离。"
                    self.record["diagnostic"] = {"code": error.code}
                elif isinstance(error, JobError) and error.code in STORAGE_HINTS:
                    self.note = STORAGE_HINTS[error.code]
                    self.record["diagnostic"] = {"code": error.code}
                elif isinstance(error, JobError) and error.code == "STATE_FAILED":
                    self.record["diagnostic"] = {"code": "RECEIPT_SAVE_FAILED"}
                elif isinstance(error, StemError):
                    self.note = str(error) + " 已取回的结果和任务记录仍保留，请排除问题后查询原任务，不要重新分离。"
                    if error.code in DIAGNOSTIC_CODES:
                        self.record["diagnostic"] = {"code": error.code}
                elif isinstance(error, OSError):
                    self.note = "本地音轨写入未完成，请检查磁盘空间和权限后查询原任务。已有结果保留，不会重新分离。"
                    self.record["diagnostic"] = {"code": "SAVE_FAILED"}
                else:
                    self.record["diagnostic"] = {"code": "QUERY_FAILED"}
                if "diagnostic" in self.record:
                    self.record["diagnostic"].update(stage=stage, errorTime=error_time())
                    if compat.IS_WINDOWS and stage == "materialize" and self.retrieval:
                        done, total = self.retrieval
                        if done < total:
                            self.record["diagnostic"].update(verifiedTracks=done, expectedTracks=total)
                    if isinstance(error, JobError) and error.http_status:
                        self.record["diagnostic"]["httpStatus"] = error.http_status
                if retry_delay:
                    try:
                        self._check_account()
                        self.pacing.delay_query(retry_delay)
                    except JobError:
                        pass  # Stay paused when ownership or durable spacing is uncertain.
                    else:
                        self._poll_interruptions += 1
                        self.record["state"] = "pending"
                try:
                    self._persist()
                except JobError:
                    if retry_delay:
                        self.record["state"] = "paused"
            # Do not return raw upstream exceptions (URLs/tokens may be present).
        finally:
            close_session(session)
            with self.lock:
                self.busy = False
        return self.snapshot()

    def pause(self):
        with self.lock:
            self._require_open()
            self._check_account()
            if self.busy:
                raise JobError("BUSY", "本次查询正在结束，请稍后停止等待。")
            if self.record and self.record["state"] in {"pending", "paused"}:
                self.record["state"] = "paused"
                self.record["autoQueryStopped"] = True
                self._persist()
            return self.snapshot()
