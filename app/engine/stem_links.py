"""Resolve public Suno share links without account state or paid requests.

The network transport is the existing bounded anonymous page downloader.  This
adapter accepts only exact official song/share paths and returns a canonical
song URL; it never fetches audio, rights, browser cookies or generation APIs.
"""
from html.parser import HTMLParser
import re
import threading
import time
import urllib.parse

import suno_download as _download


_UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_SONG_PATH = re.compile(r"/song/(" + _UUID + r")/?\Z", re.I)
_SHARE_PATH = re.compile(r"/s/[a-zA-Z0-9_-]{6,128}/?\Z")
MAX_LINK_LENGTH = 2048
RESOLVE_TIMEOUT = 20.0
MESSAGES = {
    "INVALID_LINK": "请粘贴 Suno 的歌曲链接或 Copy Link 分享链接。",
    "LINK_UNRESOLVED": "没有在分享页中找到明确的歌曲，请打开该链接后复制歌曲地址再试。",
    "LINK_AMBIGUOUS": "分享页返回的歌曲信息不一致，已停止识别；请重新复制该歌曲的链接。",
    "LINK_REDIRECT_BLOCKED": "该链接跳转到了非歌曲页面或非 Suno 官网，已停止识别。",
    "LINK_ACCESS_DENIED": "Suno 暂时不允许读取这个分享页，请在官网打开同一链接，检查是否需要登录或验证。",
    "LINK_NOT_FOUND": "这个分享链接不存在或已失效，请从 Suno 重新复制链接。",
    "LINK_RATE_LIMITED": "分享链接读取过于频繁，请稍后重试。尚未提交分轨。",
    "LINK_TIMEOUT": "读取分享链接超时，请检查网络后重试。尚未提交分轨。",
    "LINK_NETWORK_ERROR": "无法读取分享链接，请检查网络或代理连接后重试。尚未提交分轨。",
    "LINK_PROXY_ERROR": "当前代理配置无法用于读取分享链接，请检查代理设置。尚未提交分轨。",
    "LINK_RESPONSE_INVALID": "Suno 分享页返回的内容无法安全识别，请稍后重试。尚未提交分轨。",
    "CANCELLED": "已取消链接识别，尚未提交分轨。",
}


class StemLinkError(Exception):
    """Safe display code/message only; never includes URLs or server bodies."""
    def __init__(self, code):
        self.code = code if code in MESSAGES else "LINK_RESPONSE_INVALID"
        super().__init__(MESSAGES[self.code])


def normalize_stem_link(value):
    """Validate and normalize one public long/share URL, without networking.

    Share tracking queries and fragments are discarded, not sent upstream.
    Malformed inputs return an empty string so UI/API callers can pre-validate.
    """
    if not isinstance(value, str) or len(value) > MAX_LINK_LENGTH:
        return ""
    value = value.strip()
    parsed = _download._allowed_url(value, _download.PAGE_HOSTS)
    if parsed is None:
        return ""
    match = _SONG_PATH.fullmatch(parsed.path)
    if match:
        return "https://suno.com/song/" + match.group(1).lower()
    if _SHARE_PATH.fullmatch(parsed.path):
        return "https://suno.com" + parsed.path.rstrip("/")
    return ""


def _canonical_song(value, base=""):
    # URL joining is only for canonical metadata from an already validated page.
    value = urllib.parse.urljoin(base, value) if base else value
    normalized = normalize_stem_link(value)
    return normalized if "/song/" in normalized else ""


class _CanonicalPage(HTMLParser):
    def __init__(self, text):
        super().__init__(convert_charrefs=True)
        self.urls = []
        self.feed(text)
        self.close()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "link" and "canonical" in (attrs.get("rel") or "").lower().split():
            self.urls.append(attrs.get("href") or "")
        elif tag == "meta" and (attrs.get("property") or attrs.get("name") or "").lower() == "og:url":
            self.urls.append(attrs.get("content") or "")


def _link_error(error):
    code = error.code
    if code == "CANCELLED":
        return StemLinkError("CANCELLED")
    if code in {"PAGE_HTTP_401", "PAGE_HTTP_403"}:
        return StemLinkError("LINK_ACCESS_DENIED")
    if code in {"PAGE_HTTP_404", "PAGE_HTTP_410"}:
        return StemLinkError("LINK_NOT_FOUND")
    if code == "PAGE_HTTP_429":
        return StemLinkError("LINK_RATE_LIMITED")
    if "REDIRECT" in code or code == "PAGE_URL_NOT_ALLOWED":
        return StemLinkError("LINK_REDIRECT_BLOCKED")
    if code.startswith("PROXY_"):
        return StemLinkError("LINK_PROXY_ERROR")
    if "TIMEOUT" in code:
        return StemLinkError("LINK_TIMEOUT")
    if code == "NETWORK_ERROR" or re.fullmatch(r"PAGE_HTTP_5\d\d", code):
        return StemLinkError("LINK_NETWORK_ERROR")
    return StemLinkError("LINK_RESPONSE_INVALID")


def resolve_stem_link(value, *, cancel_event=None, on_status=None,
                      request_guard=None, transport=None):
    """Return ``https://suno.com/song/<uuid>`` or raise ``StemLinkError``.

    Long links use no network. Short links use anonymous GETs, with at most four
    redirects, the downloader's bounded page size and a shared 20-second budget.
    ``transport`` is a test seam; production callers leave it unset. Only the
    transport is replaceable, never the URL allowlist or redirect policy.
    """
    cancel_event = cancel_event or threading.Event()
    on_status = on_status or (lambda _message: None)
    if cancel_event.is_set():
        raise StemLinkError("CANCELLED")
    source = normalize_stem_link(value)
    if not source:
        raise StemLinkError("INVALID_LINK")
    if "/song/" in source:
        return source

    on_status("正在识别 Suno 分享链接…")
    open_request = transport or _download._open_request

    def constrained_transport(request, timeout):
        # Check every hop before opening it. Strip tracking parameters from all
        # requests, and do not allow the page client to turn into an API client.
        clean = normalize_stem_link(request.full_url)
        if not clean:
            raise _download.DownloadError("PAGE_REDIRECT_NOT_ALLOWED", no_retry=True)
        parsed = urllib.parse.urlsplit(request.full_url)
        request.full_url = urllib.parse.urlunsplit(("https", parsed.netloc.lower(),
                                                   urllib.parse.urlsplit(clean).path, "", ""))
        response = open_request(request, timeout)
        # The shared downloader compares response.geturl() with the requested
        # hop; use its original URL only after checking no transport redirect.
        if response.geturl() != request.full_url:
            response.close()
            raise _download.DownloadError("PAGE_REDIRECT_POLICY_VIOLATION", no_retry=True)
        return _ResponseURL(response, parsed._replace(fragment="").geturl())

    budget = _download._TaskBudget(cancel_event, request_guard=request_guard)
    budget.deadline = time.monotonic() + RESOLVE_TIMEOUT
    try:
        body, final_url = _download._Downloader(transport=constrained_transport)._fetch(
            source, kind="PAGE", cancel_event=cancel_event, on_status=on_status, budget=budget)
        budget.check()
    except _download.DownloadError as error:
        raise _link_error(error) from None
    try:
        page = _CanonicalPage(body.decode("utf-8", errors="replace"))
        candidates = {_canonical_song(item, final_url) for item in page.urls}
        candidates.discard("")
        final_song = _canonical_song(final_url)
        if final_song:
            candidates.add(final_song)
        if len(candidates) > 1:
            raise StemLinkError("LINK_AMBIGUOUS")
        if not candidates:
            raise StemLinkError("LINK_UNRESOLVED")
        budget.check()
        return candidates.pop()
    except _download.DownloadError as error:
        raise _link_error(error) from None
    except (ValueError, TypeError, RecursionError):
        raise StemLinkError("LINK_RESPONSE_INVALID") from None


class _ResponseURL:
    """Preserve original hop identity when only query/fragment were removed."""
    def __init__(self, response, original_url):
        self._response, self._original_url = response, original_url

    def geturl(self):
        return self._original_url

    def __getattr__(self, name):
        return getattr(self._response, name)
