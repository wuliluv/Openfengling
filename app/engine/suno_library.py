"""Bounded song browsing and explicitly confirmed account-owned trash actions.

No credentials, API response bodies, or account identifiers leave this module.
Selection is a short-lived view capability, not a new download implementation.
"""
from __future__ import annotations

import json
import hashlib
import os
import platform_compat as compat
from pathlib import Path
import stat
import tempfile
from contextlib import nullcontext
import math
import re
import secrets
import threading
import time
from urllib.parse import urlsplit, urlunsplit

import requests

from stem_suno import api_headers, _deadline_json_body
from stem_jobs import JobError
from suno_download_jobs import MAX_BATCH_SIZE

API = "https://studio-api-prod.suno.com"
PAGE_SIZE = 20
MAX_SONGS = 500
ID_RE = re.compile(r"^[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")
MEDIA_HOSTS = frozenset({"cdn1.suno.ai", "cdn2.suno.ai", "cdn1.suno.com", "cdn2.suno.com",
                        "suno.com", "d2lwuy8qc234o3.cloudfront.net", "suno-data-uploads.s3.amazonaws.com"})
MESSAGES = {
    "APP_CLOSING": "软件正在退出，请重新打开后再同步歌曲。",
    "LOGIN_REQUIRED": "请先在风聆中连接 Suno，再同步我的歌曲。",
    "ACCOUNT_CHANGED": "Suno 账号已变化，已清空旧账号列表，请重新同步。",
    "LIBRARY_BUSY": "当前有同步、上传、下载、分轨或删除操作，请完成后再试。",
    "LIBRARY_CANCELLED": "已停止同步，已有歌曲列表保留。",
    "LIBRARY_STALE": "歌曲列表已失效，请重新同步后选择歌曲。",
    "LIBRARY_SELECTION": "请选择当前歌曲列表中已完成的歌曲，每批最多 10 首。",
    "DELETE_CONFIRMATION": "请先确认要移入 Suno 回收站的歌曲。",
    "DELETE_UNKNOWN": "删除结果尚未确认，未重复发送删除。请到 Suno 回收站核对，或再次点击删除仅核对原结果；本地文件不受影响。",
    "DELETE_STORAGE": "无法保存删除保护记录，已停止操作，请检查磁盘空间和权限。",
    "SUNO_RATE_LIMITED": "Suno 暂时限制请求，请稍候再同步，不要反复点击。",
    "SUNO_FORBIDDEN": "Suno 暂未允许读取歌曲，请到官网检查账号或网页验证。",
    "SUNO_NETWORK": "歌曲同步暂时中断，请检查网络或 VPN 后重试；未开始下载。",
    "SUNO_RESPONSE": "Suno 歌曲列表暂时无法读取，请稍后重试。",
}


class LibraryError(Exception):
    def __init__(self, code, *, retry_after=0, detail=""):
        self.code = code if code in MESSAGES else "SUNO_RESPONSE"
        self.retry_after = retry_after
        # Optional trailing sentence for codes whose fix needs a local
        # location. The fixed code and base wording never change.
        super().__init__(MESSAGES[self.code] + (detail if isinstance(detail, str) else ""))


def safe_media_url(value):
    if not isinstance(value, str) or len(value) > 2048:
        return ""
    try:
        parsed = urlsplit(value)
        if (parsed.scheme != "https" or parsed.hostname not in MEDIA_HOSTS
                or parsed.username or parsed.password or parsed.port not in {None, 443}
                or "\\" in value or any(ord(char) < 32 for char in value)):
            return ""
        return urlunsplit(("https", parsed.hostname, parsed.path, "", ""))
    except ValueError:
        return ""


def normalize_song(clip):
    if not isinstance(clip, dict) or clip.get("is_trashed") is True:
        return None
    sid = clip.get("id")
    if not isinstance(sid, str) or not ID_RE.fullmatch(sid):
        return None
    metadata = clip.get("metadata") if isinstance(clip.get("metadata"), dict) else {}
    duration = 0.0
    for value in (clip.get("duration"), metadata.get("duration"), metadata.get("duration_seconds")):
        try:
            number = float(value) if not isinstance(value, bool) else 0
            if math.isfinite(number) and 0 < number <= 86400:
                duration = round(number, 2)
                break
        except (ValueError, TypeError, OverflowError):
            pass
    status = clip.get("status") if isinstance(clip.get("status"), str) else "unknown"
    status = status.strip().lower()[:32]
    title = clip.get("title") if isinstance(clip.get("title"), str) else ""
    title = " ".join(title.split())[:160] or "未命名歌曲"
    created = clip.get("created_at") or clip.get("createdAt")
    created = created[:19].replace("T", " ") if isinstance(created, str) else ""
    total = int(round(duration))
    return {"id": sid.lower(), "title": title, "createdAt": created, "duration": duration,
            "durationText": f"{total // 60:02d}:{total % 60:02d}" if total else "--:--",
            "status": status,
            "statusText": {"complete": "已完成", "submitted": "排队中", "queued": "排队中",
                           "streaming": "生成中", "error": "失败"}.get(status, "处理中"),
            "imageUrl": safe_media_url(clip.get("image_url") or clip.get("image_large_url")),
            "songUrl": "https://suno.com/song/" + sid.lower(),
            # Feed media fields are optional and can use playback-only hosts.
            # Selection passes only the canonical song URL to the existing
            # downloader, which resolves and validates the actual audio itself.
            # Do not gate completed songs on a cover/media presentation filter.
            "selectable": status == "complete"}


class SunoLibrary:
    def __init__(self, credentials, *, session_factory=requests.Session, clock=time.monotonic, receipt_path=None):
        self.credentials = credentials
        self.session_factory = session_factory
        self.clock = clock
        self.lock = threading.RLock()
        self.owner = ""
        self.view_id = ""
        self.songs = []
        self.next_page = 0
        self.has_more = False
        self.error_code = ""
        self.loading = False
        self.cancel_event = None
        self.cooldown_until = 0.0
        self.instance_id = secrets.token_hex(8)
        self.revision = 0
        self.closed = False
        self.deleting = False
        self.receipt_path = Path(receipt_path) if receipt_path else None
        self.pending_deletes = set()
        self.receipt_blocked = False
        self.quarantined_receipt = None
        if self.receipt_path is not None:
            self._load_deletes()

    def _storage_hint(self):
        """Name the one receipt file; never the folder that holds it.

        The receipt lives in the shared app data folder, right next to the
        licence and the upload history, and the fixed wording in front of
        this hint already asks the user to check disk space and permissions.
        Naming the folder there reads as "clear this folder", which would
        cost them the licence, so name the exact file instead and say that
        nothing else in that folder may be touched.
        """
        if self.receipt_path is None:
            return ''
        files = str(self.receipt_path)
        if self.quarantined_receipt is not None:
            files += '、' + str(self.quarantined_receipt)
        return (f'删除保护记录文件：{files}。'
                '请保留这些记录并联系客服核对，不要删除保护文件。'
                '同一文件夹内还有软件授权和上传历史，请不要清理整个文件夹。'
                '歌曲同步和下载仍可使用。')

    def _load_deletes(self):
        """Fail closed without rewriting a damaged deletion journal.

        A partial key cannot be reconstructed safely. Moving a damaged file
        aside and saving a best-effort subset can lose unknown operations on
        restart, so corruption blocks only deletion and leaves every byte in
        place. Prior local candidates created bounded .corrupt-N backups;
        any such unresolved backup also blocks deletion, even if the primary
        file vanished or contains only the subset previously salvaged.
        """
        for index in range(1, 21):
            backup = self.receipt_path.with_name(f'{self.receipt_path.name}.corrupt-{index}')
            try:
                backup.lstat()  # do not follow symlinks or read unknown data
            except FileNotFoundError:
                continue
            except OSError:
                self.receipt_blocked = True
                return
            self.quarantined_receipt = backup
            self.receipt_blocked = True
            return
        try:
            fd = compat.os_open(self.receipt_path, os.O_RDONLY | compat.O_NOFOLLOW | compat.O_NONBLOCK)
        except FileNotFoundError:
            return  # Normal first start: no receipts yet, nothing to heal.
        except OSError:
            self.receipt_blocked = True
            return
        try:
            with os.fdopen(fd, 'rb') as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or not compat.owned_by_current_user(info):
                    self.receipt_blocked = True
                    return
                raw = stream.read(70001)
            data = json.loads(raw)
            if len(raw) > 70000 or not isinstance(data, list) or len(data) > 1000 or any(
                    not isinstance(key, str) or not re.fullmatch(r'[a-f0-9]{64}', key) for key in data):
                raise ValueError()
            self.pending_deletes = set(data)
            return
        except (OSError, ValueError, TypeError):
            self.receipt_blocked = True

    def _save_deletes(self):
        if self.receipt_blocked or len(self.pending_deletes) > 1000:
            raise LibraryError('DELETE_STORAGE', detail=self._storage_hint())
        if self.receipt_path is None:
            return
        temporary = None
        try:
            self.receipt_path.parent.mkdir(parents=True, exist_ok=True)
            if self.receipt_path.is_symlink():
                raise OSError()
            fd, name = tempfile.mkstemp(prefix='.library-delete-', dir=self.receipt_path.parent)
            temporary = Path(name)
            with os.fdopen(fd, 'w') as stream:
                json.dump(sorted(self.pending_deletes), stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.receipt_path)
        except OSError:
            raise LibraryError('DELETE_STORAGE', detail=self._storage_hint()) from None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _clear(self):
        if self.cancel_event:
            self.cancel_event.set()
        self.songs = []
        self.next_page = 0
        self.has_more = False
        self.view_id = ""
        self.cooldown_until = 0.0
        self.revision += 1

    def _credentials(self):
        try:
            value = self.credentials()
        except Exception:
            raise LibraryError("LOGIN_REQUIRED") from None
        if (not isinstance(value, dict) or not isinstance(value.get("account_id"), str)
                or not value.get("account_id") or not isinstance(value.get("token"), str)
                or not value.get("token")):
            raise LibraryError("LOGIN_REQUIRED")
        return value

    def _current(self):
        if self.closed:
            raise LibraryError("APP_CLOSING")
        try:
            value = self._credentials()
        except LibraryError:
            self._clear()
            self.owner = ""
            self.error_code = "LOGIN_REQUIRED"
            raise
        if value["account_id"] != self.owner:
            changed = bool(self.owner or self.view_id)
            self._clear()
            self.owner = value["account_id"]
            self.error_code = "ACCOUNT_CHANGED" if changed else ""
        return value

    def _snapshot(self):
        remaining = max(0, math.ceil(self.cooldown_until - self.clock()))
        message = MESSAGES.get(self.error_code, "")
        if self.loading:
            message = "正在停止同步…" if self.cancel_event and self.cancel_event.is_set() else "正在同步 Suno 歌曲…"
        elif not message:
            message = f"已同步 {len(self.songs)} 首，可逐首下载或勾选后批量下载。" if self.view_id else "同步我的 Suno 歌曲，直接下载已有音频，不消耗 Suno 积分。"
        return {"ok": True, "viewId": self.view_id, "instanceId": self.instance_id, "revision": self.revision,
                "songs": [dict(row) for row in self.songs],
                "nextPage": self.next_page, "hasMore": self.has_more, "loading": self.loading,
                "deleting": self.deleting,
                "message": message, "errorCode": self.error_code, "cooldownSeconds": remaining,
                "limitReached": len(self.songs) >= MAX_SONGS}

    def snapshot(self):
        with self.lock:
            try:
                self._current()
            except LibraryError:
                pass
            return self._snapshot()

    def cancel(self):
        with self.lock:
            if self.cancel_event:
                self.cancel_event.set()
                self.revision += 1
            return self.snapshot()

    def shutdown(self):
        with self.lock:
            self.closed = True
            self._clear()
            self.error_code = "APP_CLOSING"

    def _check_request(self, owner, view, cancel):
        with self.lock:
            credentials = self._current()
            if self.owner != owner:
                raise LibraryError("ACCOUNT_CHANGED")
            if cancel.is_set():
                raise LibraryError("LIBRARY_CANCELLED")
            if self.view_id != view:
                raise LibraryError("LIBRARY_STALE")
            return credentials

    def _fetch_page(self, page, owner, view, cancel):
        credentials = self._check_request(owner, view, cancel)
        try:
            with self.session_factory() as session:
                # Preserve system/environment VPN support. Never redirect a
                # bearer header or silently retry against a different host.
                with session.get(API + f"/api/feed/v2?is_liked=false&limit={PAGE_SIZE}&page={page}",
                                 headers=api_headers(credentials["token"], str(credentials.get("device_id") or "")),
                                 timeout=(5, 5), allow_redirects=False, stream=True) as response:
                    self._check_request(owner, view, cancel)
                    if response.status_code == 401:
                        raise LibraryError("LOGIN_REQUIRED")
                    if response.status_code == 403:
                        raise LibraryError("SUNO_FORBIDDEN")
                    if response.status_code == 429:
                        try:
                            delay = float(response.headers.get("Retry-After", 30))
                            delay = min(300, max(15, delay)) if math.isfinite(delay) else 30
                        except (ValueError, TypeError):
                            delay = 30
                        raise LibraryError("SUNO_RATE_LIMITED", retry_after=delay)
                    if response.status_code >= 500:
                        raise LibraryError("SUNO_NETWORK")
                    if response.status_code != 200:
                        raise LibraryError("SUNO_RESPONSE")
                    # Reuse the current bounded read1/decompression helper;
                    # iter_content can wait indefinitely to fill a chunk on
                    # a slow trickle. Socket idle waits remain capped at 5s.
                    data = json.loads(_deadline_json_body(response, time.monotonic() + 20))
        except LibraryError:
            raise
        except JobError as error:
            raise LibraryError("SUNO_NETWORK" if error.code == "SUNO_TIMEOUT" else "SUNO_RESPONSE") from None
        except requests.RequestException:
            raise LibraryError("SUNO_NETWORK") from None
        except (ValueError, TypeError, UnicodeError):
            raise LibraryError("SUNO_RESPONSE") from None
        self._check_request(owner, view, cancel)
        if not isinstance(data, dict) or not isinstance(data.get("clips"), list) or len(data["clips"]) > 200:
            raise LibraryError("SUNO_RESPONSE")
        if "has_more" in data and not isinstance(data["has_more"], bool):
            raise LibraryError("SUNO_RESPONSE")
        return data

    def sync(self, *, more=False, view_id=""):
        if not isinstance(more, bool) or not isinstance(view_id, str) or len(view_id) > 64:
            raise LibraryError("LIBRARY_STALE")
        with self.lock:
            self._current()
            if self.loading or self.deleting:
                raise LibraryError("LIBRARY_BUSY")
            if self.clock() < self.cooldown_until:
                raise LibraryError("SUNO_RATE_LIMITED")
            if more and (not self.view_id or view_id != self.view_id):
                raise LibraryError("LIBRARY_STALE")
            if more and (not self.has_more or len(self.songs) >= MAX_SONGS):
                return self._snapshot()
            if not more:
                self.view_id = secrets.token_hex(16)
                self.songs = []
                self.next_page = 0
                self.has_more = False
            owner, view, page = self.owner, self.view_id, self.next_page
            cancel = self.cancel_event = threading.Event()
            self.loading = True
            self.error_code = ""
            self.revision += 1
        try:
            data = self._fetch_page(page, owner, view, cancel)
            with self.lock:
                self._check_request(owner, view, cancel)
                seen = {row["id"] for row in self.songs}
                for clip in data["clips"]:
                    row = normalize_song(clip)
                    if row and row["id"] not in seen and len(self.songs) < MAX_SONGS:
                        self.songs.append(row)
                        seen.add(row["id"])
                self.next_page = page + 1
                self.has_more = bool(data["clips"]) and len(self.songs) < MAX_SONGS and data.get("has_more", len(data["clips"]) >= PAGE_SIZE)
        except LibraryError as error:
            with self.lock:
                if self.owner == owner and self.view_id == view:
                    self.error_code = error.code
                    if error.code == "LOGIN_REQUIRED":
                        self._clear()
                    if error.retry_after:
                        self.cooldown_until = self.clock() + error.retry_after
        except Exception:
            # Third-party transport errors may include tokens or response
            # contents. Return only a fixed, actionable description.
            with self.lock:
                if self.owner == owner and self.view_id == view:
                    self.error_code = "SUNO_NETWORK"
        finally:
            with self.lock:
                self.loading = False
                self.cancel_event = None
                self.revision += 1
        return self.snapshot()

    def validate_selection(self, urls, view_id):
        with self.lock:
            self._current()
            if not self.view_id or view_id != self.view_id:
                raise LibraryError("LIBRARY_STALE")
            allowed = {row["songUrl"] for row in self.songs if row["selectable"]}
            if (not isinstance(urls, list) or not 1 <= len(urls) <= MAX_BATCH_SIZE
                    or any(not isinstance(url, str) or url not in allowed for url in urls)
                    or len(set(urls)) != len(urls)):
                raise LibraryError("LIBRARY_SELECTION")
            return list(urls)

    def delete_song(self, song_id, view_id, *, confirmed=False, account_lock=None):
        """Single explicit trash operation; unknown replies are never re-posted.

        That promise rests on the receipt file: its keys are what refuse a
        second POST. Damaged bytes are preserved and block deletion rather
        than being treated as permission to send an unknown operation again.

        The caller reserves shared app activity. The write alone fences account
        changes; status polling must not wait for the whole readback operation.
        A current account-scoped feed row is the selection capability. Details
        are checked before submission and read back after, including lost POSTs.
        """
        with self.lock:
            credentials = self._current()
            if confirmed is not True:
                raise LibraryError('DELETE_CONFIRMATION')
            if self.loading or self.deleting:
                raise LibraryError('LIBRARY_BUSY')
            if self.clock() < self.cooldown_until:
                raise LibraryError('SUNO_RATE_LIMITED')
            if not view_id or view_id != self.view_id or not any(row['id'] == song_id for row in self.songs):
                raise LibraryError('LIBRARY_STALE')
            if self.receipt_blocked:
                raise LibraryError('DELETE_STORAGE', detail=self._storage_hint())
            owner, view = self.owner, self.view_id
            key = hashlib.sha256((owner + ':' + song_id).encode()).hexdigest()
            cancel = threading.Event()
            self.deleting = True
            self.revision += 1
        post_started = False
        post_rejected = False
        def call(method, path, payload=None):
            nonlocal post_started, post_rejected
            with (account_lock if method == 'POST' and account_lock is not None else nullcontext()), self.session_factory() as session:
                fresh = self._check_request(owner, view, cancel)
                options = dict(headers=api_headers(fresh['token'], str(fresh.get('device_id') or '')),
                               timeout=(5, 5), allow_redirects=False, stream=True)
                if method == 'POST':
                    options['json'] = payload
                request = getattr(session, method.lower())
                if method == 'POST':
                    # From this boundary a transport exception may hide a
                    # successful remote write. Never infer "unsent" from the
                    # exception type after invoking the request method.
                    post_started = True
                with request(API + path, **options) as response:
                    self._check_request(owner, view, cancel)
                    if response.status_code == 429:
                        if method == 'POST':
                            post_rejected = True
                        try:
                            delay = float(response.headers.get('Retry-After', 30))
                            delay = min(300, max(15, delay)) if math.isfinite(delay) else 30
                        except (ValueError, TypeError):
                            delay = 30
                        raise LibraryError('SUNO_RATE_LIMITED', retry_after=delay)
                    if response.status_code in (401, 403):
                        if method == 'POST':
                            post_rejected = True
                        raise LibraryError('LOGIN_REQUIRED' if response.status_code == 401 else 'SUNO_FORBIDDEN')
                    if response.status_code != 200:
                        raise LibraryError('SUNO_RESPONSE')
                    if method == 'POST':
                        return None  # A 200 is NOT deletion proof. Read exact clip next.
                    return json.loads(_deadline_json_body(response, time.monotonic() + 10))
        def exact(data):
            return isinstance(data, dict) and data.get('id') == song_id
        try:
            before = call('GET', '/api/clip/' + song_id)
            if not exact(before):
                raise LibraryError('SUNO_RESPONSE')
            if before.get('is_trashed') is not True:
                with self.lock:
                    if key in self.pending_deletes:
                        raise LibraryError('DELETE_UNKNOWN')
                    self.pending_deletes.add(key)
                    try:
                        self._save_deletes()  # durable before any side effect
                    except Exception:
                        # No HTTP write was attempted. A failed local save
                        # must not poison this session with an unknown write.
                        self.pending_deletes.discard(key)
                        raise
                try:
                    call('POST', '/api/gen/trash', {'trash': True, 'clip_ids': [song_id]})
                except Exception:
                    if not post_started or post_rejected:
                        with self.lock:
                            self.pending_deletes.discard(key)
                            # The request was definitely not sent, or Suno
                            # explicitly rejected it. If clearing the durable
                            # receipt fails, report storage failure but retain
                            # the known-unsent state in memory: a later retry
                            # still has to save its receipt before any POST.
                            # A restart cannot recover that in-memory proof,
                            # so any residual disk key still fails closed.
                            self._save_deletes()
                        raise
                    # Non-definitive server failures are reconciled, not repeated.
                try:
                    after = call('GET', '/api/clip/' + song_id)
                except Exception:
                    raise LibraryError('DELETE_UNKNOWN') from None
                if not exact(after) or after.get('is_trashed') is not True:
                    raise LibraryError('DELETE_UNKNOWN')
            with self.lock:
                self._check_request(owner, view, cancel)
                # The readback above already proved is_trashed is True, so the
                # song is in the Suno trash and this operation succeeded.
                # Finish the part that cannot fail first (drop the row, reset
                # paging, clear the error), and only then try to persist the
                # receipt. Reporting a completed deletion as a failure is the
                # worse outcome: the row would stay, and a retry would find
                # before.is_trashed already True, skip the trash block and
                # fail at this same step forever.
                #
                # When that last write fails the key stays on disk while the
                # memory set no longer holds it. Inside this session the next
                # confirmed delete rewrites the file from memory and the
                # residue is gone; after a restart it is loaded back and
                # nothing in the app can remove it any more. Should the user
                # then restore this very song from the Suno trash and delete
                # it again, that delete reports DELETE_UNKNOWN for good. No
                # honest bookkeeping fixes that - the disk is what failed, so
                # a "already confirmed" note cannot be written either. The
                # message below therefore states the lasting effect and names
                # the record to preserve for support, not a file to delete.
                stale = key in self.pending_deletes or before.get('is_trashed') is not True
                self.pending_deletes.discard(key)
                self.songs = [row for row in self.songs if row['id'] != song_id]
                # Deleting shifts page offsets. Rescan from the first page on
                # next 'more', deduplicating into preserved loaded rows.
                self.next_page = 0
                self.has_more = True
                self.error_code = ''
                message = '已确认移入 Suno 回收站，本地文件保留。'
                try:
                    self._save_deletes()
                except LibraryError:
                    # Best effort only after a confirmed deletion: never raise
                    # here. Warn only when a key for this song is really left
                    # behind - arriving through the already-trashed branch
                    # writes nothing new, so an unconditional warning would
                    # promise a manual check that never happens.
                    if stale:
                        message += ('（删除保护记录未能更新。若以后在 Suno 把这首歌从回收站恢复，'
                                    '再在软件里删除它会一直提示需要人工核对。' + self._storage_hint() + '）')
            return {'ok': True, 'deletedId': song_id, 'message': message}
        except LibraryError as error:
            with self.lock:
                if self.owner == owner and self.view_id == view:
                    self.error_code = error.code
                    if error.retry_after:
                        self.cooldown_until = self.clock() + error.retry_after
            raise
        except Exception:
            raise LibraryError('SUNO_NETWORK') from None
        finally:
            with self.lock:
                self.deleting = False
                self.revision += 1
