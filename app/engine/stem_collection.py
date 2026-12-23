"""Account-scoped durable local stem history; never discard a charged journal."""
import errno
from collections import OrderedDict
import hashlib
import json
import os
import platform_compat as compat
from platform_compat import fcntl
from pathlib import Path
import re
import secrets
import tempfile
import threading

from stem_jobs import JobError, StemJobs, storage_error, error_time
from stem_local import LocalStemJobs
from stem_separation import song_id
from stem_links import resolve_stem_link, StemLinkError

TASK_ID = re.compile(r"[0-9a-f]{16}\Z")
ACCOUNT = re.compile(r"[0-9a-f]{64}\Z")
MAX_OPEN_TASKS = 4


class StemTaskCollection:
    def __init__(self, root, account, adapter, *, ffmpeg, ffprobe, pacing_factory=None):
        self.root = Path(root)
        if self.root.is_symlink():
            raise JobError("STATE_INVALID", "分轨任务目录无法确认安全性，已停止操作。")
        try:
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(self.root, 0o700)
        except OSError as error:
            raise storage_error(error) from None
        self.tasks_root = self.root / "tasks"
        if self.tasks_root.is_symlink():
            raise JobError("STATE_INVALID", "分轨历史目录无法确认安全性，已停止操作。")
        try:
            self.tasks_root.mkdir(exist_ok=True, mode=0o700)
        except OSError as error:
            raise storage_error(error) from None
        self.account, self.adapter = account, adapter
        self.ffmpeg, self.ffprobe = ffmpeg, ffprobe
        self.lock = threading.RLock()
        self._opened = OrderedDict()
        self._inflight = 0
        self.closed = False
        self.path = self.root / "index.json"
        try:
            self._lease = compat.os_open(self.root / "collection.lock", os.O_CREAT | os.O_RDWR | compat.O_NOFOLLOW, 0o600)
        except OSError as error:
            raise storage_error(error) from None
        try:
            fcntl.flock(self._lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            os.close(self._lease)
            self._lease = None
            if error.errno not in {errno.EACCES, errno.EAGAIN}:
                raise storage_error(error) from None
            raise JobError("BUSY", "另一个风聆窗口正在使用分轨历史，请回到原窗口。") from None
        try:
            # Created only after owning the account lease; all task objects
            # share the same durable gate, including history and new songs.
            self.pacing = pacing_factory(self.root) if pacing_factory else None
            if self.path.exists() or self.path.is_symlink():
                if self.path.is_symlink() or self.path.stat().st_size > 1024 * 1024:
                    raise ValueError()
                self.index = json.loads(self.path.read_text(encoding="utf-8"))
                self._validate_index()
                self._adopt_legacy_if_present()
            else:
                # A missing index alongside task directories must not silently
                # forget potentially charged requests and create a blank task.
                if any(self.tasks_root.iterdir()):
                    raise ValueError()
                tid = secrets.token_hex(8)
                self.index = {"version": 1, "current": tid, "tasks": [
                    {"id": tid, "label": "分轨任务 1", "account": None}]}
                owner = self._legacy_owner()
                if owner is not None:
                    self.index["tasks"][0].update(account=owner, storage="legacy")
                self._persist()
            self.current_task_id = self.index["current"]
            self._current = self._open(self.current_task_id)
        except Exception as error:
            for job in self._opened.values():
                try:
                    job.close()
                except Exception:
                    pass  # Cleanup must not replace the original storage error.
            if self._lease is not None:
                try:
                    os.close(self._lease)
                except OSError:
                    pass
                self._lease = None
            if isinstance(error, JobError):
                raise
            if isinstance(error, OSError):
                raise storage_error(error) from None
            raise JobError("STATE_INVALID", "分轨历史索引无法读取，已保留原任务，请勿删除记录后重试。") from None

    def _validate_index(self):
        data = self.index
        if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("tasks"), list):
            raise ValueError()
        entries = data["tasks"]
        if not 1 <= len(entries) <= 5000:
            raise ValueError()
        for entry in entries:
            if (not isinstance(entry, dict) or not TASK_ID.fullmatch(str(entry.get("id", "")))
                    or not re.fullmatch(r"分轨任务 [1-9][0-9]{0,4}", str(entry.get("label", "")))
                    or (entry.get("account") is not None and not ACCOUNT.fullmatch(str(entry["account"])))
                    or entry.get("storage", "task") not in {"task", "legacy"}
                    or ("pendingReview" in entry and type(entry["pendingReview"]) is not bool)
                    or (entry.get("storage") == "legacy" and entry.get("account") is None)):
                raise ValueError()
            if entry.get("pendingReview"):
                proof = entry.get("pendingReviewProof")
                if (not isinstance(proof, dict) or set(proof) != {"job", "source"}
                        or not any(proof.values()) or any(value is not None and
                            (not isinstance(value, str) or not ACCOUNT.fullmatch(value)) for value in proof.values())):
                    raise ValueError()
            receipt_proof = entry.get("pendingReviewReceipt")
            if receipt_proof is not None and (not entry.get("pendingReview")
                    or not isinstance(receipt_proof, str) or not ACCOUNT.fullmatch(receipt_proof)):
                raise ValueError()
            if "pendingReviewRefresh" in entry and (entry["pendingReviewRefresh"] is not True or not receipt_proof):
                raise ValueError()
        ids = [entry["id"] for entry in entries]
        if (len(set(ids)) != len(ids) or data.get("current") not in ids
                or sum(entry.get("storage") == "legacy" for entry in entries) > 1):
            raise ValueError()

    def _legacy_owner(self):
        """Inspect only the previous single-job journals; never move or rewrite."""
        owners = set()
        for path, limit in ((self.root / "source.json", 4096),
                            (self.root / "separation" / "task.json", 16384)):
            if path.parent.is_symlink() or path.is_symlink():
                raise ValueError()
            if path.exists():
                if not path.is_file() or path.stat().st_size > limit:
                    raise ValueError()
                data = json.loads(path.read_text(encoding="utf-8"))
                owner = data.get("account") if isinstance(data, dict) else None
                if not isinstance(owner, str) or not ACCOUNT.fullmatch(owner):
                    raise ValueError()
                owners.add(owner)
        if len(owners) > 1:
            raise ValueError()
        return next(iter(owners), None)

    def _adopt_legacy_if_present(self):
        owner = self._legacy_owner()
        legacy = next((entry for entry in self.index["tasks"] if entry.get("storage") == "legacy"), None)
        if legacy:
            if owner is None or owner != legacy["account"]:
                raise ValueError()
            return
        if owner is None:
            return
        # Also recover an index created by an earlier collection implementation
        # which did not yet register its adjacent single-job journals.
        if len(self.index["tasks"]) >= 5000:
            raise ValueError()
        tid = secrets.token_hex(8)
        previous = self._entry(self.index["current"])
        self.index["tasks"].append({"id": tid, "label": "分轨任务 " + str(len(self.index["tasks"]) + 1),
                                    "account": owner, "storage": "legacy"})
        previous_root = self.tasks_root / previous["id"]
        if (previous["account"] is None and not (previous_root / "source.json").exists()
                and not (previous_root / "separation" / "task.json").exists()):
            self.index["current"] = tid
        self._persist()

    def _persist(self):
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.root, delete=False) as output:
                temporary = Path(output.name)
                os.chmod(temporary, 0o600)
                json.dump(self.index, output, ensure_ascii=False)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, self.path)
            compat.fsync_directory(self.root)
        except OSError:
            raise JobError("STATE_FAILED", "无法保存分轨历史，已停止新任务。请检查空间和权限，已有结果会保留。") from None
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass

    def _entry(self, tid):
        return next((entry for entry in self.index["tasks"] if entry["id"] == tid), None)

    def _task_path(self, tid):
        entry = self._entry(tid)
        return self.root if entry and entry.get("storage") == "legacy" else self.tasks_root / tid

    def _open(self, tid):
        if tid not in self._opened:
            path = self._task_path(tid)
            if path.is_symlink():
                raise JobError("STATE_INVALID", "分轨历史路径无法确认安全性，已停止操作。")
            entry = self._entry(tid)
            if entry is not None and entry["account"] is not None and not path.is_dir():
                raise JobError("STATE_INVALID", "这条分轨历史的目录缺失，已停止重新提交。请保留索引并联系客服。")
            # Close only idle objects, never their journals or audio. Reserve
            # one slot before opening so a long history does not exhaust FDs.
            self._trim_opened(MAX_OPEN_TASKS - 1)
            if len(self._opened) >= MAX_OPEN_TASKS:
                raise JobError("BUSY", "有多条分轨记录尚未安全落盘，已停止打开更多任务以避免系统卡死。请检查磁盘空间和文件夹权限后重试，原记录不会删除。")
            # Resolve the durable journal/index transaction before launching
            # a cache verifier. Otherwise a storage error could leave a busy
            # worker holding the per-task lease while construction fails.
            job = LocalStemJobs(path, self.account, self.adapter,
                                ffmpeg=self.ffmpeg, ffprobe=self.ffprobe, restore_local=False,
                                pacing=self.pacing)
            job.source_guard = lambda fingerprint, different_source_confirmed=False, task_id=tid: self._guard_unresolved(
                fingerprint=fingerprint, exclude=task_id, different_source_confirmed=different_source_confirmed)
            try:
                self._retire_resolved_web_review(tid, job)
                # A retained review keeps a fingerprint of this journal's bytes;
                # only its own refresh transaction may rewrite that journal.
                retained = self._entry(tid)
                job.jobs.restore_local_async(self.ffmpeg, keep_journal=bool(retained and retained.get("pendingReview")))
            except Exception:
                try:
                    job.close()
                except Exception:
                    pass
                raise
            self._opened[tid] = job
        else:
            self._retire_resolved_web_review(tid, self._opened[tid])
        self._opened.move_to_end(tid)
        return self._opened[tid]

    def _retire_resolved_web_review(self, tid, job):
        """Recover only the prior fence -> adopted receipt transition.

        The job journal is written before the collection index. If an index
        write fails or the process stops between them, the adopted journal must
        still bind the same account, song and mode to a verified receipt, and the
        source file must equal the retained fence's. Missing or inconsistent evidence
        never clears a generic pending-review record.

        previousJournalSha256 is deliberately no longer compared with the index
        proof: helper submission events and the Windows manual reopen rewrite a
        deferred web fence before import, and 5.0.1 did not advance the index
        proof for them, so byte equality disabled the whole stem panel on every
        launch with no way out. A pending web fence cannot change song or mode
        (StemJobs.prepare_web_handoff), and adopting a receipt never submits or
        charges again; the bindings above are the evidence that matters.
        """
        entry = self._entry(tid)
        if not entry or not entry.get("pendingReview"):
            return
        if entry.get("pendingReviewReceipt"):
            # This receipt was already known when the user kept the task.
            # It is reconciled by the read-only refresh transaction below,
            # not the older unknown-web-task -> adopted-receipt transition.
            return
        with job.jobs.lock:
            record = job.jobs.record or {}
            web = record.get("webHandoff", {})
            if web.get("state") != "adopted" or not job.jobs.record_saved:
                return
            proof = entry.get("pendingReviewProof", {})
            receipt = record.get("receipt")
            if (record.get("account") != entry.get("account")
                    or not job.jobs._valid_receipt(receipt, record.get("mode"))
                    or len(receipt["ids"]) != (12 if record.get("mode") == "auto_split" else 2)
                    or web.get("bankId") != job.jobs._web_bank_id(record["account"], record["song"],
                        record["mode"], receipt["ids"])
                    or not proof.get("job")
                    or self._journal_fingerprints(tid)["source"] != proof.get("source")):
                raise JobError("STATE_INVALID", "已收养回执与原待核对账本不一致，已保留原记录并停止新任务。")
            entry.pop("pendingReview", None)
            entry.pop("pendingReviewProof", None)
            try:
                self._persist()
            except Exception:
                entry.update(pendingReview=True, pendingReviewProof=proof)
                raise

    def _reanchor_web_review(self, entry):
        """Re-take a stale proof while the journal is still an unanswered web fence.

        5.0.1 rewrote deferred web fences (helper events, Windows manual
        reopen) without advancing the index proof, and an index write can
        still fail after a journal write. While the journal is still the same
        account's pending, receipt-less official-site fence and the source file
        is unchanged, nothing was charged or adopted that the proof protects;
        re-anchoring lets the user leave, resume or import instead of locking
        every later stem task of the account.
        """
        if not entry.get("pendingReview") or entry.get("pendingReviewReceipt"):
            return False
        original = entry.get("pendingReviewProof") or {}
        try:
            current = self._journal_fingerprints(entry["id"])
            record = json.loads((self._task_path(entry["id"]) / "separation" / "task.json").read_text(encoding="utf-8"))
        except (JobError, OSError, ValueError):
            return False
        web = record.get("webHandoff") if isinstance(record, dict) else None
        if (current == original or not current["job"] or current["source"] != original.get("source")
                or not isinstance(record, dict) or record.get("state") != "unknown"
                or record.get("receipt") is not None or record.get("account") != entry.get("account")
                or not isinstance(web, dict) or web.get("state") != "pending" or web.get("version") not in {1, 2}):
            return False
        entry["pendingReviewProof"] = current
        try:
            self._persist()
        except Exception:
            entry["pendingReviewProof"] = original
            raise
        return True

    def _web_review_proof_before(self, tid):
        """Fingerprint a deferred web fence before an in-app journal write."""
        entry = self._entry(tid)
        if not entry or not entry.get("pendingReview") or entry.get("pendingReviewReceipt"):
            return None
        self._reanchor_web_review(entry)
        try:
            before = self._journal_fingerprints(tid)
        except JobError:
            return None
        return before if before == entry.get("pendingReviewProof") else None

    def _advance_web_review_proof(self, tid, before):
        """Carry an intact retained proof across this app's own journal write.

        Only a proof that matched the journal immediately before the write is
        advanced, and only when the source file is unchanged; anything else
        keeps the original fence for the integrity checks to report.
        """
        entry = self._entry(tid)
        if before is None or not entry or not entry.get("pendingReview") or entry.get("pendingReviewReceipt"):
            return
        original = entry.get("pendingReviewProof")
        if original != before:
            return
        try:
            after = self._journal_fingerprints(tid)
        except JobError:
            return
        if after == before or not after["job"] or after["source"] != before["source"]:
            return
        entry["pendingReviewProof"] = after
        try:
            self._persist()
        except Exception:
            entry["pendingReviewProof"] = original
            raise

    def _trim_opened(self, limit=MAX_OPEN_TASKS):
        # Public new/select operations are additionally guarded by the server's
        # export/save activity reservation. Do not reclaim any job while a
        # collection call is in flight, nor one holding an unsaved receipt.
        if self._inflight:
            return
        for tid, job in list(self._opened.items()):
            if len(self._opened) <= limit:
                break
            if tid == getattr(self, "current_task_id", None) or not job.can_release():
                continue
            try:
                job.close()
            except JobError as error:
                if error.code == "BUSY":
                    continue
                raise
            del self._opened[tid]

    def _identity(self):
        identity = self.account()
        if not isinstance(identity, str) or not identity:
            raise JobError("LOGIN_REQUIRED", "请先连接 Suno 原账号，分轨历史会保留。")
        return hashlib.sha256(identity.encode()).hexdigest()

    def _require_open(self):
        if self.closed:
            raise JobError("CLOSED", "分轨窗口已关闭，请重新打开。")

    def _owned(self, *, bind=False):
        self._require_open()
        identity = self._identity()
        entry = self._entry(self.current_task_id)
        if entry["account"] is not None and entry["account"] != identity:
            raise JobError("ACCOUNT_CHANGED", "当前任务属于另一个 Suno 账号，请切回原账号或选择当前账号的历史任务。")
        if bind and entry["account"] is None:
            entry["account"] = identity
            try:
                self._persist()  # account binding is durable before any mutation
            except Exception:
                entry["account"] = None
                raise
        return identity

    def activity_busy(self):
        # Never wait behind a filesystem or status lock during native close.
        if not self.lock.acquire(blocking=False):
            return True
        try:
            return bool(self._inflight or any(job.activity_busy() for job in self._opened.values()))
        finally:
            self.lock.release()

    @property
    def workspace(self):
        with self.lock:
            try:
                self._owned()
            except JobError:
                return None
            return self._current.workspace

    def _history_state(self, tid):
        if tid in self._opened:
            return self._opened[tid].snapshot()["state"]
        root = self._task_path(tid)
        if root.is_symlink():
            return "unavailable"
        for path, field, limit in ((root / "separation" / "task.json", "state", 16384),
                                   (root / "source.json", "phase", 4096)):
            try:
                if path.parent.is_symlink() or path.is_symlink():
                    return "unavailable"
                if path.exists():
                    if path.stat().st_size > limit:
                        return "unavailable"
                    value = json.loads(path.read_text(encoding="utf-8")).get(field)
                    return value if value in {"idle", "prepared", "submitting", "pending", "paused", "ready", "failed", "unknown"} else "paused"
            except (OSError, ValueError, TypeError, AttributeError):
                return "unavailable"
        return "idle"

    def snapshot(self):
        with self.lock:
            result = self._current.snapshot()
            try:
                identity = self._identity()
            except JobError:
                identity = None
            entry = self._entry(self.current_task_id)
            permitted = identity is not None and entry["account"] in {None, identity}
            if not permitted:
                result = {"ok": True, "trial": True, "state": "account_required", "message": "请连接任务原账号，或选择当前账号的历史任务。",
                          "canSubmit": False, "canRefresh": False, "canResume": False, "canPause": False,
                          "localFile": False}
            # The cache verifier can finish after the task snapshot above but
            # before this aggregate probe. Keep that snapshot's busy flag:
            # combining an old paused state with a newer idle flag makes the
            # caller stop polling before it ever receives the ready result.
            busy = bool(result.get("busy") or self.activity_busy())
            cooling = bool(self.pacing and self.pacing.snapshot()["submitCooldownSeconds"])
            # Opening a blank form or a saved result never submits to Suno.
            # Completed/verified audio must remain usable during submit pacing.
            can_leave = self._current.can_archive()
            can_select = can_leave or (self._current.can_release() and self._current.jobs.record is None and self._current.source is None)
            result.update(currentTaskId=self.current_task_id,
                          canNew=bool(permitted and not self.closed and not busy and can_leave),
                          canSelect=bool(identity and not self.closed and not busy and (not cooling or can_select)), busy=busy)
            result["canDefer"] = bool(permitted and not self.closed and not busy and not cooling and self._current.can_defer())
            if entry.get("pendingReview"):
                message = str(result.get("message", "")).strip()
                retained = "这条任务已保留待核对，不会自动重复提交。请在原账号下打开它并点击重新检测；若仍提示记录变化，请先检查磁盘空间和文件夹权限。"
                if compat.IS_WINDOWS and result.get("webHandoffPending"):
                    message = message.removeprefix("这首歌的官网分轨任务已保留。").strip()
                    retained = "这首歌已保留待核对。请用原账号点“重新读取结果”，不会再次提交或扣积分。"
                elif (compat.IS_WINDOWS and permitted and entry.get("pendingReviewReceipt")
                      and not entry.get("pendingReviewRefresh")):
                    # An intact receipt needs no disk repair. In particular,
                    # do not ask for a manual check during a scheduled retry.
                    retained = ""
                    if (result.get("state") == "paused" and not busy and not result.get("autoQuery")
                            and "查询原任务" not in message):
                        retained = "回执已保留，可点“查询原任务”继续取回。"
                result["message"] = (message + " " + retained).strip()
            result["differentSourceConfirmationRequired"] = False
            if permitted and result.get("canSubmit") and not busy:
                try:
                    result["differentSourceConfirmationRequired"] = self._guard_unresolved()
                except JobError as error:
                    # Corrupt/missing retained journals still fail closed. Merely
                    # lacking an old audio digest is a scoped confirmation, not
                    # a permanent ban on all local songs.
                    result.update(canSubmit=False, errorCode=error.code, message=str(error))
            result["history"] = [{"id": item["id"], "label": item["label"], "state": self._history_state(item["id"])}
                                 for item in self.index["tasks"] if identity and item["account"] == identity]
            for item in result["history"]:
                item["pendingReview"] = self._entry(item["id"]).get("pendingReview", False)
                if item["id"] in self._opened and self._opened[item["id"]].jobs.local_restore:
                    item["localRestore"] = True  # Windows only: checking local files, not waiting on Suno
            return result

    def _journal_fingerprints(self, tid):
        root = self._task_path(tid)
        proof = {}
        for key, path, limit in (("job", root / "separation" / "task.json", 16384), ("source", root / "source.json", 4096)):
            if root.is_symlink() or not root.is_dir() or path.parent.is_symlink() or path.is_symlink():
                raise JobError("STATE_INVALID", "待核对原任务目录不可确认，已停止新提交；请保留历史，不要删除记录。")
            if not path.exists():
                proof[key] = None
                continue
            try:
                if not path.is_file() or path.stat().st_size > limit:
                    raise ValueError()
                proof[key] = hashlib.sha256(path.read_bytes()).hexdigest()
            except (OSError, ValueError):
                raise JobError("STATE_INVALID", "待核对原任务账本不可读取，已停止新提交；请保留记录。") from None
        return proof

    def _guard_unresolved(self, *, sid=None, fingerprint=None, exclude=None, different_source_confirmed=False):
        """Known source identities cannot bypass a retained uncertainty fence."""
        with self.lock:
            identity = self._identity()
            needs_confirmation = False
            for entry in self.index["tasks"]:
                if entry["id"] == (exclude or self.current_task_id) or entry["account"] != identity:
                    continue
                root = self._task_path(entry["id"])
                records = []
                for path, limit in ((root / "separation" / "task.json", 16384), (root / "source.json", 4096)):
                    if root.is_symlink() or path.parent.is_symlink() or path.is_symlink():
                        raise JobError("STATE_INVALID", "历史记录路径不可确认，已停止新提交，请保留记录。")
                    if not path.exists():
                        records.append({})
                        continue
                    try:
                        if not path.is_file() or path.stat().st_size > limit:
                            raise ValueError()
                        value = json.loads(path.read_text(encoding="utf-8"))
                        if not isinstance(value, dict) or value.get("account") != identity:
                            raise ValueError()
                    except (OSError, ValueError):
                        raise JobError("STATE_INVALID", "历史任务归属或记录不可确认，已停止新提交，请保留记录。") from None
                    records.append(value)
                job, source = records
                if entry.get("pendingReview"):
                    self._verify_retained_receipt(entry, job)
                unresolved = (job.get("state") in {"unknown", "submitting", "pending", "paused", "preparing"}
                              or (not job and source.get("phase") in {"unknown", "initializing", "uploading", "finishing", "creating_clip"}))
                # A query interrupted after its journal write must keep its
                # original same-song fence until explicitly queried again.
                unresolved = unresolved or bool(entry.get("pendingReviewReceipt"))
                if entry.get("pendingReview") and not unresolved:
                    raise JobError("STATE_INVALID", "待核对账本状态不一致，已停止新提交，请保留原任务。")
                if not unresolved:
                    continue
                if sid and sid in {job.get("song"), source.get("clipId")}:
                    raise JobError("UNRESOLVED_SOURCE", "这首歌仍有结果未明的原任务，不能通过新任务再次分离。请在历史记录中核对，原记录保留。")
                digest = source.get("contentSha256")
                if not digest:
                    needs_confirmation = True
                if fingerprint and digest == fingerprint:
                    raise JobError("UNRESOLVED_SOURCE", "这份音频仍有待核对原任务，已停止上传。请先在分离记录中核对原任务，不要重复提交。")
            # Do not return early on confirmation: every same-song fence and
            # retained-journal integrity check above remains authoritative.
            if fingerprint and needs_confirmation and different_source_confirmed is not True:
                raise JobError("SOURCE_CONFIRM_DIFFERENT", "还有一首旧歌曲的分轨结果待核对，软件无法自动比对。若这次选择的是另一首歌，请在开始前勾选确认；旧任务会继续保留。本次尚未上传或分离。")
            return needs_confirmation

    @staticmethod
    def _receipt_identity(record):
        """Stable receipt identity only; not a proof of successful separation."""
        mode = record.get("mode", "lead_vocal") if isinstance(record, dict) else None
        if (not isinstance(record, dict) or mode not in {"lead_vocal", "auto_split"}
                or not isinstance(record.get("account"), str) or not ACCOUNT.fullmatch(record["account"])
                or not re.fullmatch(r"[0-9a-f]{12}", str(record.get("requestId", "")))
                or not StemJobs._valid_receipt(record.get("receipt"), mode)):
            return None
        try:
            sid = song_id("https://suno.com/song/" + str(record.get("song", "")))
        except Exception:
            return None
        value = [record["account"], sid, record["requestId"], mode, record["receipt"], record.get("webHandoff")]
        return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def _verify_retained_receipt(self, entry, record):
        self._reanchor_web_review(entry)
        proof = self._journal_fingerprints(entry["id"])
        original = entry.get("pendingReviewProof")
        receipt = entry.get("pendingReviewReceipt")
        if receipt:
            try:
                saved_record = json.loads((self._task_path(entry["id"]) / "separation/task.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                saved_record = {}
            if self._receipt_identity(record) != receipt or self._receipt_identity(saved_record) != receipt:
                raise JobError("STATE_INVALID", "原分轨回执身份已变化，已停止新提交；请保留记录并联系客服。")
        if proof != original and not (receipt and entry.get("pendingReviewRefresh") is True
                and proof["source"] == original.get("source") and proof["job"]):
            raise JobError("STATE_INVALID", "待核对原任务账本缺失或已变化，已停止新提交且保留原历史。请重新打开该待核对任务并点击重新检测；若仍失败，请检查磁盘空间和文件夹权限。")
        return proof

    def _begin_retained_refresh(self, tid, job):
        entry = self._entry(tid)
        if not entry or not entry.get("pendingReviewReceipt"):
            return False
        self._verify_retained_receipt(entry, job.jobs.record or {})
        if entry.get("pendingReviewRefresh") is not True:
            entry["pendingReviewRefresh"] = True
            try:
                self._persist()  # durable before a query changes its journal
            except Exception:
                entry.pop("pendingReviewRefresh", None)
                raise
        return True

    def _finish_retained_refresh(self, tid, job):
        entry = self._entry(tid)
        if not entry or not entry.get("pendingReviewRefresh") or not job.can_release():
            return
        proof = self._verify_retained_receipt(entry, job.jobs.record or {})
        previous = dict(entry)
        if job.jobs.record["state"] in {"ready", "failed"}:
            for key in ("pendingReview", "pendingReviewProof", "pendingReviewReceipt", "pendingReviewRefresh"):
                entry.pop(key, None)
        else:
            entry["pendingReviewProof"] = proof
            entry.pop("pendingReviewRefresh", None)
        try:
            self._persist()
        except Exception:
            entry.clear()
            entry.update(previous)
            raise

    def diagnostic_snapshot(self, *, account_key=None):
        """Current in-memory task only; caller has already selected its account."""
        with self.lock:
            return self._current.diagnostic_snapshot(account_key=account_key)

    def _dispatch(self, name, *args, **kwargs):
        with self.lock:
            identity = self._owned(bind=name in {"start", "stage"})
            if self._inflight:
                raise JobError("BUSY", "分轨操作正在进行，请不要重复点击或切换任务。")
            if name == "stage":
                expected = kwargs.pop("expected_task_id", None)
                if kwargs.get("different_source_confirmed") is True and expected != self.current_task_id:
                    raise JobError("SOURCE_CONFIRM_STALE", "当前账号或分轨任务已变化，请重新检测状态并确认这次选择的歌曲。本次未上传或分离。")
            if name == "start":
                if self.pacing:
                    self.pacing.check_submit()
                if kwargs.get("confirmed") is not True:
                    raise JobError("CONFIRM_COST", "请先确认本次分离会按 Suno 规则消耗积分。")
                mode = kwargs.get("mode", "lead_vocal")
                if not isinstance(mode, str) or mode not in {"lead_vocal", "auto_split"}:
                    raise JobError("INVALID_MODE", "请选择有效的分轨方式。")
            self._inflight += 1
            job = self._current
            tid = self.current_task_id
        retained_refresh = False
        try:
            if name in {"refresh", "pause"}:
                with self.lock:
                    retained_refresh = self._begin_retained_refresh(tid, job)
            if name == "start":
                def same_operation():
                    with self.lock:
                        if self._owned() != identity or self._current is not job:
                            raise JobError("ACCOUNT_CHANGED", "链接识别期间账号或任务已变化，本次未提交分轨，请重新检测状态。")
                class ResolutionGuard:
                    def check(self):
                        same_operation()

                    def mark(self):
                        # No account credential/cost is involved in this page
                        # read. The resolver itself stops on rate limiting.
                        pass
                try:
                    canonical = resolve_stem_link(args[0] if args else kwargs.get("url", ""), request_guard=ResolutionGuard())
                except StemLinkError as error:
                    same_operation()
                    # A failed anonymous lookup is diagnostic only, never a paid
                    # task fence. Preserve any prior submission journal intact.
                    with job.jobs.lock:
                        if job.jobs.record is None:
                            job.jobs.note = ""
                            try:
                                job.jobs._persist_preflight(identity, {"code": "PREFLIGHT_FAILED", "stage": "preflight",
                                    "preflightStep": "link_resolution", "upstreamCode": error.code, "errorTime": error_time()})
                            except OSError:
                                job.jobs.preflight_saved = False
                    raise JobError(error.code, str(error)) from None
                with self.lock:
                    same_operation()
                    self._guard_unresolved(sid=song_id(canonical))
                if args:
                    args = (canonical, *args[1:])
                else:
                    kwargs["url"] = canonical
            getattr(job, name)(*args, **kwargs)
        finally:
            with self.lock:
                try:
                    if retained_refresh:
                        self._finish_retained_refresh(tid, job)
                finally:
                    self._inflight -= 1
        return self.snapshot()

    def start(self, *args, **kwargs):
        return self._dispatch("start", *args, **kwargs)

    def _web_dispatch(self, name, *, task_id=None, url="", mode="lead_vocal", bank_id=None,
                      auto_submit=False, confirmed=False, event_kind=None):
        with self.lock:
            identity = self._owned(bind=name == "prepare_web_handoff")
            if self._inflight:
                raise JobError("BUSY", "分轨操作正在进行，请不要重复点击或切换任务。")
            if name != "prepare_web_handoff" and (not isinstance(task_id, str) or not TASK_ID.fullmatch(task_id)):
                raise JobError("TASK_NOT_FOUND", "官网协作需要明确的原分轨任务，请重新检测状态。")
            if task_id is not None and task_id != self.current_task_id:
                raise JobError("TASK_NOT_FOUND", "分轨任务已切换，请返回原任务再读取官网结果。")
            job, tid = self._current, self.current_task_id
            self._inflight += 1
        try:
            def same_operation():
                with self.lock:
                    if self._owned() != identity or self._current is not job or self.current_task_id != tid:
                        raise JobError("ACCOUNT_CHANGED", "账号或任务已变化，本次官网协作已停止。")
            if name == "prepare_web_handoff":
                if not isinstance(mode, str) or mode not in {"lead_vocal", "auto_split"}:
                    raise JobError("INVALID_MODE", "请选择有效的分轨方式。")
                if url:
                    class Guard:
                        def check(self):
                            same_operation()
                        def mark(self):
                            pass
                    try:
                        url = resolve_stem_link(url, request_guard=Guard())
                    except StemLinkError as error:
                        raise JobError(error.code, str(error)) from None
                else:
                    retained = job.jobs.record or {}
                    retained_web = retained.get("webHandoff", {})
                    if (retained.get("state") == "unknown" and retained.get("receipt") is None
                            and isinstance(retained_web, dict) and retained_web.get("state") == "pending"
                            and retained_web.get("version") in {1, 2}):
                        # Reopen only the durable original operation. A blank
                        # form after restart does not choose another source/mode.
                        url = "https://suno.com/song/" + retained["song"]
                        mode = retained["mode"]
                    else:
                        source = job.source or {}
                        if source.get("phase") != "clip_ready" or not source.get("clipId"):
                            raise JobError("INVALID_LINK", "请先输入 Suno 已生成歌曲的链接。")
                        url = "https://suno.com/song/" + source["clipId"]
                same_operation()
                self._guard_unresolved(sid=song_id(url))
                with self.lock:
                    before = self._web_review_proof_before(tid)
                if before is None:
                    result = job.prepare_web_handoff(url, mode=mode, auto_submit=auto_submit, confirmed=confirmed)
                else:
                    # A retained fence only reopens its durable journal; that
                    # path never reaches the network, so pin the proof across
                    # the write instead of racing a helper event.
                    with self.lock:
                        if self._web_review_proof_before(tid) != before:
                            raise JobError("BUSY", "分轨任务状态刚刚变化，请再点一次。")
                        result = job.prepare_web_handoff(url, mode=mode, auto_submit=auto_submit,
                                                         confirmed=confirmed)
                        self._advance_web_review_proof(tid, before)
            elif name == "list_web_results":
                result = job.list_web_results()
            elif name == "import_web_result":
                result = job.import_web_result(bank_id)
            elif name == "web_submission_event":
                result = job.web_submission_event(event_kind)
            else:
                raise JobError("INVALID_ACTION", "不支持的官网协作操作。")
            same_operation()
            # A formerly deferred web task now has a durable, reverified
            # receipt. Retire only its pending-review index proof, not journals
            # or audio; otherwise later history guards would flag the resolved
            # journal as tampered because its bytes legitimately changed.
            if name == "import_web_result":
                with self.lock:
                    self._retire_resolved_web_review(tid, job)
        finally:
            with self.lock:
                self._inflight -= 1
        return {**(self.snapshot() if name == "import_web_result" else result), "taskId": tid}

    def prepare_web_handoff(self, url, *, mode="lead_vocal", auto_submit=False, confirmed=False):
        return self._web_dispatch("prepare_web_handoff", url=url, mode=mode,
                                  auto_submit=auto_submit, confirmed=confirmed)

    def web_submission_event(self, task_id, kind):
        # A helper acknowledgement is not a second remote operation. Persist
        # it even while list_web_results is waiting on the network. Holding the
        # collection lock pins ownership/current task; the job lock serializes
        # the short local journal write, not the remote query.
        with self.lock:
            self._owned()
            if (not isinstance(task_id, str) or not TASK_ID.fullmatch(task_id)
                    or task_id != self.current_task_id):
                raise JobError("TASK_NOT_FOUND", "分轨任务已切换，请返回原任务再读取官网结果。")
            before = self._web_review_proof_before(task_id)
            result = self._current.web_submission_event(kind)
            self._advance_web_review_proof(task_id, before)
            return {**result, "taskId": task_id}

    def list_web_results(self, task_id):
        return self._web_dispatch("list_web_results", task_id=task_id)

    def import_web_result(self, task_id, bank_id):
        return self._web_dispatch("import_web_result", task_id=task_id, bank_id=bank_id)

    def stage(self, *args, **kwargs):
        return self._dispatch("stage", *args, **kwargs)

    def resume(self, *args, **kwargs):
        return self._dispatch("resume", *args, **kwargs)

    def refresh_async(self):
        # Reserve the existing collection interlock before starting the worker.
        # The worker calls the already-tested synchronous query; no second
        # submit or parallel refresh is introduced here.
        with self.lock:
            self._owned()
            entry = self._entry(self.current_task_id)
            if not entry or not entry.get("pendingReviewReceipt"):
                # Ordinary tasks retain the existing worker and immediate
                # validation errors. Only retained receipts need a durable
                # checkpoint around their read-only journal update.
                return self._dispatch("refresh_async")
            if self.activity_busy():
                raise JobError("BUSY", "分轨查询正在进行，请稍候；不会重复分离。")
            job, tid = self._current, self.current_task_id
            retained = self._begin_retained_refresh(tid, job)
            self._inflight += 1
            def query():
                try:
                    job.refresh()
                except Exception:
                    with job.jobs.lock:
                        job.jobs.note = "查询暂未完成，原任务和回执已保留。请稍后重新检测状态。"
                finally:
                    with self.lock:
                        try:
                            if retained:
                                self._finish_retained_refresh(tid, job)
                        except JobError as error:
                            with job.jobs.lock:
                                job.jobs.note = str(error)
                        except Exception:
                            with job.jobs.lock:
                                job.jobs.note = "查询后的历史记录未完成保存，原回执已保留。请稍后重新检测状态。"
                        finally:
                            self._inflight -= 1
            try:
                threading.Thread(target=query, daemon=True).start()
            except Exception:
                self._inflight -= 1
                raise JobError("BUSY", "无法启动查询，请稍后再试。不会重新分离。") from None
        return self.snapshot()

    def refresh(self):
        return self._dispatch("refresh")

    def pause(self):
        return self._dispatch("pause")

    def defer_current(self, *, confirmed=False):
        with self.lock:
            self._owned()
            if confirmed is not True:
                raise JobError("CONFIRM_REVIEW", "请先核对原账号记录，并确认保留待核对任务；这不会取消云端任务或退回积分。")
            if self.activity_busy() or not self._current.can_defer():
                raise JobError("BUSY", "当前任务不能挂起；请先等待正在进行的步骤结束。")
            return self.new_task(_defer=True)

    def new_task(self, *, _defer=False):
        with self.lock:
            identity = self._owned()
            if self.pacing and (_defer or not self._current.can_archive()):
                self.pacing.check_submit()
            if self.activity_busy() or not (self._current.can_defer() if _defer else self._current.can_archive()):
                raise JobError("BUSY", "请先完成当前任务或确认其处理失败，再开始下一首；结果未明确的任务不能跳过，原记录不会删除。")
            if len(self.index["tasks"]) >= 5000:
                raise JobError("STATE_FAILED", "分轨历史数量已达本地保护上限，请联系客服整理，现有结果会保留。")
            tid = secrets.token_hex(8)
            previous = self.current_task_id
            previous_entry = self._entry(previous)
            if previous_entry.get("pendingReview"):
                self._verify_retained_receipt(previous_entry, self._current.jobs.record or {})
            previous_review = previous_entry.get("pendingReview")
            previous_proof = previous_entry.get("pendingReviewProof")
            previous_receipt = previous_entry.get("pendingReviewReceipt")
            previous_refresh = previous_entry.get("pendingReviewRefresh")
            proof = self._journal_fingerprints(previous) if _defer else None
            receipt_proof = self._receipt_identity(self._current.jobs.record or {}) if _defer else None
            entry = {"id": tid, "label": "分轨任务 " + str(len(self.index["tasks"]) + 1), "account": identity}
            job = self._open(tid)
            self.index["tasks"].append(entry)
            self.index["current"] = tid
            if _defer:
                previous_entry["pendingReview"] = True
                previous_entry["pendingReviewProof"] = proof
                if receipt_proof:
                    previous_entry["pendingReviewReceipt"] = receipt_proof
                previous_entry.pop("pendingReviewRefresh", None)
            try:
                self._persist()
            except Exception:
                self.index["tasks"].pop()
                self.index["current"] = previous
                if previous_review is None:
                    previous_entry.pop("pendingReview", None)
                else:
                    previous_entry["pendingReview"] = previous_review
                if previous_proof is None:
                    previous_entry.pop("pendingReviewProof", None)
                else:
                    previous_entry["pendingReviewProof"] = previous_proof
                for key, value in (("pendingReviewReceipt", previous_receipt), ("pendingReviewRefresh", previous_refresh)):
                    if value is None:
                        previous_entry.pop(key, None)
                    else:
                        previous_entry[key] = value
                job.close()
                self._opened.pop(tid, None)
                self._discard_blank_task(tid)
                self._trim_opened()
                raise
            self.current_task_id, self._current = tid, job
            self._trim_opened()
            return self.snapshot()

    def _discard_blank_task(self, tid):
        """Remove only the unindexed, never-started directory from new_task()."""
        if not isinstance(tid, str) or not TASK_ID.fullmatch(tid) or self._entry(tid) is not None:
            return False
        path = self.tasks_root / tid
        try:
            if path.is_symlink() or not path.is_dir():
                return False
            entries = {item.relative_to(path).as_posix(): item for item in path.rglob("*")}
            if set(entries) - {"separation", "separation/owner.lock"}:
                return False
            lock = entries.get("separation/owner.lock")
            if lock is not None:
                if lock.is_symlink() or not lock.is_file() or lock.stat().st_size != 0:
                    return False
                lock.unlink()
            separation = entries.get("separation")
            if separation is not None:
                if separation.is_symlink() or not separation.is_dir():
                    return False
                separation.rmdir()
            path.rmdir()
            return True
        except OSError:
            return False

    def select_task(self, task_id):
        with self.lock:
            self._require_open()
            identity = self._identity()
            blank = self._current.can_release() and self._current.jobs.record is None and self._current.source is None
            if self.pacing and not (self._current.can_archive() or blank):
                self.pacing.check_submit()
            if self.activity_busy():
                raise JobError("BUSY", "分轨仍在处理或导出，请完成后再切换历史。")
            entry = self._entry(task_id) if isinstance(task_id, str) and TASK_ID.fullmatch(task_id) else None
            if entry is None or entry["account"] != identity:
                raise JobError("TASK_NOT_FOUND", "未找到当前 Suno 账号的这条分轨任务。")
            job = self._open(task_id)
            previous = self.index["current"]
            self.index["current"] = task_id
            try:
                self._persist()
            except Exception:
                self.index["current"] = previous
                raise
            self.current_task_id, self._current = task_id, job
            self._trim_opened()
            return self.snapshot()

    def close(self):
        with self.lock:
            if self.closed:
                return
            if self.activity_busy():
                raise JobError("BUSY", "分轨任务尚未结束，请等待当前步骤完成后再退出。")
            for job in self._opened.values():
                job.close()
            self.closed = True
            if self._lease is not None:
                os.close(self._lease)
                self._lease = None
