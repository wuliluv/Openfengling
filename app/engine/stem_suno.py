"""Explicitly injected Suno adapter for the local stem trial, never auto-enabled.

Contract checked against Suno's public web client on 2026-09-26. All mutations
are single attempts. No cookie scraping, mutable token refresh, CAPTCHA bypass,
slice upload, cleanup registration or retry of an ambiguous charged request.
"""
import json
import io
import base64
import re
from pathlib import Path
import time
import zlib
from urllib.parse import urlsplit
import uuid

import requests
import platform_compat as compat
from urllib3.exceptions import ReadTimeoutError

from stem_jobs import JobError, RESULT_HINTS
from stem_separation import UUID_RE
from suno_download import download_completed_result, DownloadError, _USER_AGENT as USER_AGENT

API = "https://studio-api-prod.suno.com"
MAX_JSON = 2 * 1024 * 1024
MAX_WEB_STEM_PAGES = 20
WEB_STEM_READ_BUDGET = 18.0
WEB_STEM_IDLE_READ_TIMEOUT = 2.0
DIRECT_RESULT_AUDIO_HOSTS = frozenset(("d2lwuy8qc234o3.cloudfront.net", "cdn1.suno.ai", "cdn2.suno.ai",
                                       "suno-data-uploads.s3.amazonaws.com"))


def _deadline_json_body(response, deadline):
    """Read available wire chunks, not a filled 64 KiB decoded buffer.

    The deadline bounds this body loop and is checked between raw reads; each
    socket idle wait is separately capped. Requests DNS, TLS and response-header
    parsing are not a hard wall-clock deadline. This path requests identity but
    also decodes gzip/zlib-deflate locally with a bounded decoded JSON size.
    """
    encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
    if encoding not in {"", "identity", "gzip", "deflate"}:
        raise JobError("SUNO_RESPONSE", "官网结果的压缩格式无法确认，未导入。", http_status=response.status_code)
    decoder = zlib.decompressobj(31 if encoding == "gzip" else zlib.MAX_WBITS) if encoding in {"gzip", "deflate"} else None
    chunks, size, wire_size = [], 0, 0
    def check_time():
        if time.monotonic() >= deadline:
            raise JobError("SUNO_TIMEOUT", "读取官网分轨清单超时，请稍后再读取；不会发起分离。")
    def append(chunk):
        nonlocal size
        size += len(chunk)
        if size > MAX_JSON:
            raise JobError("SUNO_RESPONSE", "Suno 返回数据超出可处理范围，请复制排障信息。", http_status=response.status_code)
        chunks.append(chunk)
    while True:
        check_time()
        # decode_content=True may itself keep reading compressed bytes until
        # output appears. Read raw once, then decode under our own deadline.
        try:
            chunk = response.raw.read1(4096, decode_content=False)
        except ReadTimeoutError:
            raise JobError("SUNO_TIMEOUT", "读取官网分轨清单超时，请稍后再读取；不会发起分离。") from None
        check_time()
        if not chunk:
            break
        wire_size += len(chunk)
        if wire_size > MAX_JSON + 65536:
            raise JobError("SUNO_RESPONSE", "Suno 返回数据超出可处理范围，请复制排障信息。", http_status=response.status_code)
        if decoder is None:
            append(chunk)
            continue
        try:
            append(decoder.decompress(chunk, MAX_JSON - size + 1))
            while decoder.unconsumed_tail:
                check_time()
                append(decoder.decompress(decoder.unconsumed_tail, MAX_JSON - size + 1))
        except zlib.error:
            raise JobError("SUNO_RESPONSE", "官网结果压缩数据不完整，未导入。", http_status=response.status_code) from None
    if decoder is not None:
        try:
            append(decoder.flush(MAX_JSON - size + 1))
        except zlib.error:
            raise JobError("SUNO_RESPONSE", "官网结果压缩数据不完整，未导入。", http_status=response.status_code) from None
        if not decoder.eof or decoder.unused_data:
            raise JobError("SUNO_RESPONSE", "官网结果压缩数据不完整或包含额外内容，未导入。", http_status=response.status_code)
    check_time()
    return b"".join(chunks)


def api_headers(token, device):
    # Same public timestamp envelope used by the existing upload/download
    # clients. This is NOT an authentication or CAPTCHA challenge token.
    timestamp = base64.b64encode(json.dumps({"timestamp": int(time.time() * 1000)},
                                separators=(",", ":")).encode()).decode("ascii")
    headers = {"Authorization": "Bearer " + token, "Origin": "https://suno.com",
               "Referer": "https://suno.com/", "Accept": "application/json, text/plain, */*",
               "User-Agent": USER_AGENT,
               "Browser-Token": json.dumps({"token": timestamp}, separators=(",", ":"))}
    if device:
        headers["Device-Id"] = device
    return headers


def _stem_verification_failure(response):
    """Recognize one official generate error enum; never expose its body.

    A failed or malformed body must not replace the known HTTP status with a
    transport guess. Only the caller's exact generate failure uses this read.
    """
    try:
        raw = bytearray()
        for chunk in response.iter_content(65536):
            if len(raw) + len(chunk) > MAX_JSON:
                return False
            raw.extend(chunk)
        result = json.loads(raw)
        return (isinstance(result, dict) and
                result.get("error_type") == "token_validation_failed")
    except Exception:
        return False


class UploadBody(io.BytesIO):
    """Keep multipart bytes exact but send in bounded socket writes, not one
    sendall of an entire song under the socket's connection timeout."""
    def __init__(self, body):
        super().__init__(body)
        self.deadline = time.monotonic() + 300

    def read(self, size=-1):
        if time.monotonic() > self.deadline:
            raise requests.exceptions.Timeout("upload deadline exceeded")
        return super().read(65536 if size < 0 else min(size, 65536))


def _can_repeat_web_read(error, deadline):
    # Called only for a bounded, read-only source lookup or list GET.
    return (compat.IS_WINDOWS and deadline is not None and error.http_status is None
            and (error.code == "SUNO_TIMEOUT" or getattr(error, "transient_tls_eof", False))
            and deadline - time.monotonic() >= 4.5)


def transport_error(error, *, upload=False):
    """Expose a useful category, never exception text containing signed URLs."""
    prefix = "UPLOAD" if upload else "SUNO"
    if isinstance(error, requests.exceptions.SSLError):
        category, hint = "TLS", "安全连接（TLS）中断或证书验证未通过"
    elif isinstance(error, requests.exceptions.ProxyError):
        category, hint = "PROXY", "代理连接失败"
    elif isinstance(error, requests.exceptions.Timeout):
        category, hint = "TIMEOUT", "网络连接或传输超时"
    else:
        category, hint = "NETWORK", "网络通信中断或响应格式异常"
    action = "音频上传" if upload else "与 Suno 通信"
    return JobError(prefix + "_" + category,
                    action + "时" + hint + "。请检查网络或 VPN；原请求结果尚未确认，请保留任务记录，不要重新提交。")


def checked_url(value, *, storage=False):
    try:
        p = urlsplit(value)
        host = (p.hostname or "").lower()
        allowed = host.endswith(".amazonaws.com") if storage else (
            host.endswith(".suno.ai") or host.endswith(".suno.com"))
        if p.scheme != "https" or not allowed or p.username or p.password or p.port not in {None, 443}:
            raise ValueError()
        return value
    except (TypeError, ValueError):
        raise JobError("REMOTE_ADDRESS", "Suno 返回的文件地址无法确认安全性，已停止传输，请保留任务记录。") from None


def valid_id(value):
    if not isinstance(value, str) or not UUID_RE.fullmatch(value):
        raise JobError("REMOTE_RECEIPT", "Suno 返回的上传编号不完整，已停止重复提交，请保留任务记录。")
    return value


def direct_result_audio_url(record):
    """Return one exact authenticated-result media URL, never derive one.

    This is separate from Suno's `/api/download/clip` allowance.  The caller
    obtained the record from the account-pinned result list for the verified
    receipt.  Keep the host allowlist as strict as the completed-media fetcher.
    """
    def checked(value):
        if (not isinstance(value, str) or not value or "\\" in value
                or any(ord(char) <= 0x20 or ord(char) == 0x7f for char in value)):
            return ""
        try:
            parsed = urlsplit(value)
            host = (parsed.hostname or "").lower()
            if (parsed.scheme.lower() != "https" or parsed.username or parsed.password
                    or parsed.port not in {None, 443} or host not in DIRECT_RESULT_AUDIO_HOSTS
                    or parsed.netloc.lower() not in DIRECT_RESULT_AUDIO_HOSTS):
                return ""
            return parsed._replace(scheme="https", netloc=host, fragment="").geturl()
        except (TypeError, ValueError):
            return ""

    if not isinstance(record, dict):
        return ""
    direct = checked(record.get("audio_url"))
    if direct:
        return direct
    media = record.get("media_urls")
    if not isinstance(media, list) or len(media) > 8:
        return ""
    matches = []
    for item in media:
        if (not isinstance(item, dict) or item.get("delivery") != "progressive"
                or item.get("content_type") not in {"m4a-opus", "audio/mp4", "audio/mpeg"}):
            continue
        url = checked(item.get("url"))
        if url and url not in matches:
            matches.append(url)
    return matches[0] if len(matches) == 1 else ""


def _track_download_error(error):
    """Only map downloader-owned codes. Never copy exception text or signed URLs."""
    code = error.code if isinstance(error.code, str) else ""
    match = re.fullmatch(r"(AUDIO|RIGHTS)_HTTP_([1-5][0-9]{2})", code)
    status = int(match[2]) if match else None
    if status == 429:
        return JobError("SUNO_RATE_LIMIT", "音轨下载受到限流。", http_status=status,
                        retry_after=getattr(error, "retry_after", None))
    if code == "CERTIFICATE_FAILED":
        category = "RESULT_TLS"
    elif code in {"PROXY_UNSUPPORTED", "PROXY_CONFIGURATION_INVALID"}:
        category = "RESULT_PROXY"
    elif code in {"REQUEST_TIMEOUT", "TASK_TIMEOUT", "AUDIO_IDLE_TIMEOUT", "RIGHTS_IDLE_TIMEOUT"}:
        category = "RESULT_TIMEOUT"
    elif code == "NETWORK_ERROR":
        category = "RESULT_NETWORK"
    elif code == "AUDIO_LENGTH_MISMATCH":
        category = "RESULT_INCOMPLETE"
    elif code.startswith(("RIGHTS_", "LICENSE_", "DOWNLOAD_LICENSE_")):
        category = "RESULT_RIGHTS"
    elif status in {401, 403, 404, 410}:
        category = "RESULT_PERMISSION"
    elif status:
        category = "RESULT_HTTP"
    elif code.startswith("AUDIO_") or code in {"RESULT_FORMAT_UNSUPPORTED", "DECRYPTED_AUDIO_INVALID"}:
        category = "RESULT_AUDIO"
    else:
        category = "RESULT_DOWNLOAD"
    return JobError(category, RESULT_HINTS[category], http_status=status)


def _fetch_track(row, sid, fallback):
    url = direct_result_audio_url(row)
    if not url:
        raise JobError("RESULT_PERMISSION", "Suno 暂未返回这条分轨的播放媒体，请稍后查询原任务，不要重新分离。")
    try:
        if compat.IS_WINDOWS:
            return download_completed_result(sid, url, windows_stem=True)
        return download_completed_result(sid, url)
    except DownloadError as error:
        if compat.IS_WINDOWS:
            raise _track_download_error(error) from None
        raise JobError("RESULT_DOWNLOAD", fallback) from None


class SunoStemAdapter:
    """credentials() is supplied by the existing verified login layer.

    Returns account_id, token, optional device_id. Credentials stay in memory.
    This module does not read production files or discover browser credentials.
    """
    def __init__(self, credentials, *, ffmpeg):
        self.credentials = credentials
        self.ffmpeg = ffmpeg

    def account(self):
        return self.credentials().get("account_id", "")

    def bind_account(self, identity):
        current = self.credentials()
        if current.get("account_id") != identity or not current.get("token"):
            raise JobError("LOGIN_REQUIRED", "请重新连接 Suno 后再试。")
        return SunoStemSession(identity, current["token"], current.get("device_id", ""), self.ffmpeg)


class SunoStemSession:
    def __init__(self, identity, token, device, ffmpeg):
        self.account_id = identity
        self._token = token
        self._device = device
        self.ffmpeg = ffmpeg
        # One account-pinned connection pool. Default adapters have no retries;
        # credentials are per request, never defaults that could reach storage.
        self._http = requests.Session()
        self._last_status = None

    def close(self):
        self._http.close()

    def _api(self, method, path, body=None, *, deadline=None):
        self._last_status = None
        headers = api_headers(self._token, self._device)
        timeout = (10, 45)
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= .1:
                raise JobError("SUNO_TIMEOUT", "读取官网分轨清单超时，请稍后再读取；不会发起分离。")
            connect = min(3.0, remaining / 2)
            # Only bounded Windows source checks and result list reads.
            idle = WEB_STEM_IDLE_READ_TIMEOUT
            if compat.IS_WINDOWS and ((method == "GET" and "/stems" in path)
                                      or (method == "POST" and path == "/api/feed/v3")):
                idle = 5.0
            timeout = (connect, min(idle, remaining - connect))
            headers["Accept-Encoding"] = "identity"
        # Connection reuse does not authorize retries: a timeout may happen
        # after Suno accepts a charged job. Keep adapters at max_retries=0.
        try:
            with self._http.request(method, API + path, json=body, headers=headers,
                                  timeout=timeout, allow_redirects=False, stream=True) as response:
                status = response.status_code
                self._last_status = status
                # Keep these established status classifications authoritative;
                # none requires reading a potentially sensitive error body.
                if status == 401:
                    raise JobError("SUNO_LOGIN", "Suno 登录已失效，请重新连接原账号。已有任务不会重新提交。", http_status=status)
                if status == 429:
                    from stem_pacing import retry_after_seconds
                    raise JobError("SUNO_RATE_LIMIT", "Suno 暂时限制请求频率。请等待倒计时后查询原任务，不要连续点击分离。", http_status=status,
                                   retry_after=retry_after_seconds(response.headers.get("Retry-After")))
                if status == 402:
                    raise JobError("SUNO_CREDITS", "Suno 返回积分或套餐限制，请在 Suno 核对余额和分离权限。", http_status=status)
                if status == 403:
                    raise JobError("SUNO_FORBIDDEN", "Suno 拒绝了这次请求（HTTP 403），具体原因尚未确认，请复制排障信息。", http_status=status)
                if status == 424:
                    raise JobError("SUNO_CONTENT_REJECTED", "Suno 拒绝处理这段音频，请在官网查看具体内容提示。软件不会改切片绕过限制。", http_status=status)
                if not 200 <= status < 300:
                    if (method == "POST" and path == "/api/generate/v2-web/" and
                            _stem_verification_failure(response)):
                        raise JobError("SUNO_VERIFICATION", "Suno 要求完成网页验证。请在 Suno 核对原任务并完成验证后再查询；软件不会绕过验证或重复提交分离。", http_status=status)
                    raise JobError("SUNO_HTTP", "Suno 服务未返回成功结果（HTTP %s），已停止自动重试，请查询原任务。" % status, http_status=status)
                if deadline is not None:
                    content = _deadline_json_body(response, deadline)
                else:
                    chunks, size = [], 0
                    for chunk in response.iter_content(65536):
                        size += len(chunk)
                        if size > MAX_JSON:
                            raise JobError("SUNO_RESPONSE", "Suno 返回数据超出可处理范围，请复制排障信息。", http_status=status)
                        chunks.append(chunk)
                    content = b"".join(chunks)
                try:
                    result = json.loads(content)
                    if deadline is not None and time.monotonic() >= deadline:
                        raise JobError("SUNO_TIMEOUT", "读取官网分轨清单超时，请稍后再读取；不会发起分离。")
                    return result
                except (ValueError, UnicodeError):
                    raise JobError("SUNO_RESPONSE", "Suno 返回的数据格式无法识别，请复制排障信息。", http_status=status) from None
        except JobError:
            raise
        except Exception as error:
            failure = transport_error(error)
            # Whitelist interrupted TLS streams. Never retry a certificate
            # failure, an unknown handshake error or an HTTP response.
            if (compat.IS_WINDOWS and isinstance(error, requests.exceptions.SSLError)
                    and "UNEXPECTED_EOF_WHILE_READING" in str(error)
                    and "CERTIFICATE" not in str(error).upper()):
                failure.transient_tls_eof = True
            raise failure from None

    def verify_web_source(self, sid, *, deadline=None):
        """Read one source only; never run generation eligibility or submit."""
        extra = {"deadline": deadline} if deadline is not None else {}
        # The first song lookup has its usual transport settings. Allow only
        # an early interruption to spend what remains of the same read window.
        retry_deadline = deadline
        if compat.IS_WINDOWS and deadline is None:
            retry_deadline = time.monotonic() + WEB_STEM_READ_BUDGET
        query = {"filters": {"ids": {"presence": "True", "clipIds": [valid_id(sid)]}}, "limit": 1}
        try:
            result = self._api("POST", "/api/feed/v3", query, **extra)
        except JobError as exc:
            # This specific POST only reads one clip before the offer exists.
            # Never replay /web/prepare, a browser command or generation.
            if not _can_repeat_web_read(exc, retry_deadline):
                raise
            time.sleep(1.5)
            result = self._api("POST", "/api/feed/v3", query, deadline=retry_deadline)
        clips = result.get("clips") if isinstance(result, dict) else None
        if not isinstance(clips, list) or any(not isinstance(clip, dict) for clip in clips):
            raise JobError("SUNO_RESPONSE", "Suno 歌曲列表格式无法识别，请复制排障信息。", http_status=self._last_status)
        if len(clips) != 1 or clips[0].get("id") != sid or clips[0].get("status") != "complete":
            raise JobError("SOURCE_NOT_READY", "这首歌还未准备好或当前账号无法访问，请核对 Suno 原账号。")

    def web_result_banks(self, sid):
        """Official read-only lists: one page is one bank, never merged/rebuilt.

        This shape is observed in the public StemsModal client. An unexpected
        response fails closed; a synthetic fixture is not live API validation.
        """
        sid = valid_id(sid)
        deadline = time.monotonic() + WEB_STEM_READ_BUDGET
        retry_available = compat.IS_WINDOWS

        def read_page(path):
            nonlocal retry_available
            try:
                return self._api("GET", path, deadline=deadline)
            except JobError as exc:
                # One retry across the whole list, under the original deadline.
                # Never retry submit, upload, auth, rate limits or malformed data.
                if not retry_available or not _can_repeat_web_read(exc, deadline):
                    raise
                retry_available = False
                time.sleep(1.5)
            return self._api("GET", path, deadline=deadline)

        result = read_page("/api/clip/%s/stems/pages" % sid)
        pages = result.get("pages") if isinstance(result, dict) else None
        if type(pages) is not int or not 0 <= pages <= MAX_WEB_STEM_PAGES:
            raise JobError("WEB_RESULT_LIMIT", "官网分轨清单的页数无法确认或超出本地验证上限，未导入任何音轨。")
        banks = []
        for page in range(pages):
            if time.monotonic() >= deadline:
                raise JobError("SUNO_TIMEOUT", "读取官网分轨清单超时，请稍后再读取；不会发起分离。")
            result = read_page("/api/clip/%s/stems?page=%d" % (sid, page))
            bank = result.get("stems") if isinstance(result, dict) else None
            if (not isinstance(bank, list) or len(bank) > 24
                    or any(not isinstance(clip, dict) for clip in bank)):
                raise JobError("SUNO_RESPONSE", "官网分轨分组格式无法确认，未导入任何音轨。")
            banks.append(bank)
        return banks

    def preflight(self, sid):
        # A read-only feed request. Do not use display names to bind identities.
        step = "song_lookup"
        # Official generation eligibility check, before StemJobs persists any
        # paid-submission fence. Never obtain or forward a challenge token.
        try:
            self.verify_web_source(sid)
            step = "verification_check"
            eligibility = self._api("POST", "/api/c/check", {"ctype": "generation"})
            if isinstance(eligibility, dict) and eligibility.get("required") is True:
                raise JobError("SUNO_VERIFICATION", "Suno 要求完成网页验证，本次尚未提交分离。", http_status=self._last_status)
            if not isinstance(eligibility, dict) or eligibility.get("required") is not False:
                raise JobError("SUNO_CHECK_RESPONSE", "Suno 验证检查返回格式无法确认，本次尚未提交分离。", http_status=self._last_status)
        except JobError as error:
            error.preflight_step = step
            raise

    def upload_init(self):
        return self._api("POST", "/api/uploads/audio/", {"extension": "wav", "upload_type": "studio_file_upload"})

    def upload_bytes(self, ticket, path):
        url = checked_url(ticket.get("url"), storage=True)
        fields = ticket.get("fields")
        if not isinstance(fields, dict) or not fields or any(not isinstance(k, str) or not isinstance(v, str) for k, v in fields.items()):
            raise JobError("UPLOAD_TICKET", "上传凭据不完整，未继续传输。请保留任务记录。")
        try:
            with Path(path).open("rb") as source:
                prepared = requests.Request("POST", url, data=fields,
                    files={"file": ("source.wav", source, "audio/wav")}).prepare()
            with UploadBody(prepared.body) as body, requests.post(
                    url, data=body, headers={k: prepared.headers[k] for k in ("Content-Type", "Content-Length")},
                    timeout=(10, 120), allow_redirects=False, stream=True) as response:
                if not 200 <= response.status_code < 300:
                    raise JobError("UPLOAD_HTTP", "音频存储服务未确认上传成功（HTTP %s）。已停止重复上传，请保留任务记录。" % response.status_code)
        except JobError:
            raise
        except Exception as error:
            raise transport_error(error, upload=True) from None

    def upload_finish(self, upload_id):
        return self._api("POST", "/api/uploads/audio/%s/upload-finish/" % valid_id(upload_id),
                         {"upload_type": "studio_file_upload", "upload_filename": "source.wav"})

    def upload_status(self, upload_id):
        return self._api("GET", "/api/uploads/audio/%s/" % valid_id(upload_id))

    def upload_clip(self, upload_id):
        data = self._api("POST", "/api/uploads/audio/%s/initialize-clip/" % valid_id(upload_id), {})
        return valid_id(data.get("clip_id"))

    def submit(self, sid, *, mode="lead_vocal"):
        # Observed official Split from mix and Auto Split contracts.
        # CAPTCHA null is not a bypass: the server
        # may reject it; never fabricate a challenge token or retry rejection.
        payload = {"task": "gen_stem", "generation_type": "TEXT", "mv": "chirp-v3-5-b",
                   "continue_clip_id": valid_id(sid), "stem_type_id": 91,
                   "stem_type_group_name": "Lead Vocal", "stem_task": "extract", "stem_name": "Lead Vocal",
                   "prompt": "", "title": "", "tags": "", "negative_tags": "", "make_instrumental": True,
                   "token": None, "token_provider": None, "transaction_uuid": str(uuid.uuid4()),
                   "metadata": {"is_remix": True, "create_mode": "custom", "disable_volume_normalization": False}}
        if mode == "auto_split":
            # Official Auto Split UI: GenStem / FX / Twelve / twelve.
            payload.update(stem_type_group_name="Twelve", stem_task="twelve")
            payload.pop("stem_name")
        elif mode != "lead_vocal":
            raise JobError("INVALID_MODE", "请选择有效的分轨方式。")
        result = self._api("POST", "/api/generate/v2-web/", payload)
        return {"ids": [clip.get("id") for clip in result.get("clips", [])]}

    def poll(self, receipt):
        result = self._api("POST", "/api/feed/v3", {"filters": {"ids": {"presence": "True", "clipIds": receipt["ids"]}}, "limit": len(receipt["ids"])})
        return result.get("clips", [])

    def materialize(self, clips, pair, directory, on_track=None):
        from stem_multitrack import PairStemWorkspace
        by_id = {clip.get("id"): clip for clip in clips if isinstance(clip, dict)}
        def fetch(sid):
            return _fetch_track(by_id.get(sid), sid, "部分音轨暂未取回。已校验结果会保留，请查询原任务继续下载，不要重新分离。")
        return PairStemWorkspace(pair, directory, ffmpeg=self.ffmpeg, fetch=fetch, on_track=on_track)

    def materialize_tracks(self, tracks, directory, on_track=None):
        from stem_multitrack import MultiStemWorkspace
        by_id = {track.get("id"): track for track in tracks if isinstance(track, dict)}
        def fetch(sid):
            return _fetch_track(by_id.get(sid), sid, "部分音轨暂未下载完成。已校验的轨道会保留，请查询原任务继续取回，不要重新分离。")
        return MultiStemWorkspace(tracks, directory, ffmpeg=self.ffmpeg, fetch=fetch, accompaniment=True, on_track=on_track)
