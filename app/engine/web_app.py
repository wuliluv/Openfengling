#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

try:
    import cgi  # Python < 3.13 自带；3.13 起被移除，走下方 fallback
except Exception:
    cgi = None
import concurrent.futures
import io
import mmap
import hashlib
import hmac
import json
import os
import platform
import queue
import re
import socket
import ssl
import shutil
import signal
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
import weakref
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional

import platform_compat as compat
import lyrics_converter
import auto_updater
import manual_upgrade
import login_security
import helper_compatibility
import login_onboarding
import channel_config
import ui_identity
import upload_cooldown
import cleanup_protocol
import suno_download_jobs
import suno_library
import suno_session

# ── 卡密授权 ─────────────────────────────────────────────────────────────────
# 授权、数据和登录隔离只读取当前构建配置；禁止模块各自硬编码或接受旧环境覆盖。
PRIVATE_LICENSE_API_URL = channel_config.LICENSE_API_URL
channel_config.apply_environment()
# web_app 本身就在 engine 目录，直接 import 即可；保险起见把本目录加进 sys.path。
_ENGINE_DIR = str(Path(__file__).resolve().parent)
if _ENGINE_DIR not in sys.path:
    sys.path.insert(0, _ENGINE_DIR)
try:
    import license_client  # noqa: E402
    from license_client import LicenseError  # noqa: E402
except Exception:  # 授权模块缺失也不能让整个服务起不来
    license_client = None  # type: ignore

    class LicenseError(RuntimeError):  # type: ignore
        pass

# ── 防破解守卫（多点校验 + 编译水印）────────────────────────────────────────
# 软模式（默认）失败只告警不拦；硬模式（SUNO_GUARD_ENFORCE=1）失败终止。
# import / initialize 全程吞异常，绝不让 guard 把服务搞崩。
try:
    import license_guard  # noqa: E402
except Exception:
    license_guard = None  # type: ignore


def _status_machine_id() -> str:
    """状态页展示的机器码。Windows 探针没跑完时不让页面干等（后台读，稍后再取）。"""
    try:
        peek = getattr(license_client, "peek_machine_id", None)
        value = peek() if callable(peek) else None
        if not isinstance(value, str):  # 没有这个接口的授权模块：照旧同步取。
            value = license_client.machine_id()
        return str(value or "")
    except Exception:
        return ""


def _license_status_payload(force: bool = False) -> dict[str, Any]:
    """给 /api/license/status 用：即使未激活/出错也尽量带机器码，界面要展示给客服。

    Windows 首次打开、还没卡密时，机器码探针在后台读，激活页立刻出来
    （machineIdPending=true，页面稍后再取）；激活时直接用读好的结果。
    有卡密时先验证（顺带读好机器码），再取机器码，不再各跑一轮探针。
    force=True：客户手动点“重试”，不复用最近一次（含离线宽限）的结果。
    """
    mid = ""
    label = ""
    if license_client is not None:
        try:
            label = license_client.machine_label()
        except Exception:
            label = ""
    if license_client is None:
        customer_error = customer_error_payload(
            "RUNTIME_REPAIR_REQUIRED", "授权模块未就绪，请重新安装最新版。"
        )
        return {
            "activated": False,
            "machineId": mid,
            "machineLabel": label,
            "message": customer_error["message"],
            "customerError": customer_error,
        }
    try:
        current_key = str(license_client.current_license_key() or "").strip()
    except Exception:
        current_key = ""
    # 首次打开、尚未填写卡密是正常初始状态，不应先给客户弹一个 UNKNOWN 错误。
    if not current_key:
        mid = _status_machine_id()
        return {
            "activated": False,
            "machineId": mid,
            "machineIdPending": not mid,
            "machineLabel": label,
            "message": "",
            "customerError": None,
        }
    try:
        # force：客户手动点“重试”，不复用最近一次（含离线宽限）的结果。
        res = license_client.verify_license(force=True) if force else license_client.verify_license()
        mid = _status_machine_id()
        status = str(getattr(res, "status", "") or "")
        payload = {
            "activated": True,
            "machineId": mid,
            "machineLabel": label,
            "status": status,
            "message": getattr(res, "message", ""),
            "key": (current_key[:8] + "…") if current_key else "",
            "data": getattr(res, "data", {}) or {},
        }
        if status == "cached":
            # 卡密已保存且 24 小时内同一张卡在线校验成功过，只是这次没连上：
            # 进入主界面，显示“重新连接中”，不弹激活页。
            reason = payload["data"] if isinstance(payload["data"], dict) else {}
            detail_code = str(reason.get("detailCode") or "")
            customer_error = customer_error_payload("LICENSE_SERVICE_UNREACHABLE", detail_code=detail_code)
            last_verify = reason.get("lastVerify") if isinstance(reason.get("lastVerify"), dict) else {}
            payload.update({
                "degraded": True,
                "message": customer_error["message"],
                "customerError": customer_error,
                "data": last_verify,
            })
        return payload
    except LicenseError as exc:
        mid = _status_machine_id()
        customer_error = _license_customer_error(exc)
        _record_license_error(exc, customer_error)
        payload = {
            "activated": False,
            "machineId": mid,
            "machineLabel": label,
            "message": customer_error["message"],
            "customerError": customer_error,
        }
        if customer_error["errorCode"] == "LICENSE_SERVICE_UNREACHABLE":
            # 只是连不上：页面只给“重新连接”，不引导重输或更换卡密。
            payload.update({"keySaved": True, "serviceUnreachable": True})
        elif customer_error["errorCode"] in {"MACHINE_ID_UNAVAILABLE", "LICENSE_SERVICE_ERROR",
                                             *_LICENSE_LOCAL_STATE_CODES}:
            # 不是服务器明确拒绝：只给“重试”，不引导重输或更换卡密。
            payload.update({"keySaved": True, "retryOnly": True})
        return payload
    except Exception as exc:
        mid = _status_machine_id()
        # 本机处理意外（不是服务器拒绝）：卡密已保存，只给“重试”。
        customer_error = _license_customer_error(exc)
        _record_license_error(exc, customer_error)
        return {
            "activated": False,
            "machineId": mid,
            "machineLabel": label,
            "message": customer_error["message"],
            "customerError": customer_error,
            "keySaved": True,
            "retryOnly": True,
        }


def _ensure_licensed() -> None:
    """上传前调用：未激活/失效抛 LicenseError。"""
    if license_client is None:
        raise LicenseError("授权模块未就绪，请联系客服。")
    license_client.verify_license()


# 与 license_client.EXPLICIT_REJECTION_CODES 一致：服务器明确拒绝，永远不当网络问题。
_LICENSE_EXPLICIT_REJECTIONS = frozenset({
    "key_not_found", "expired", "disabled", "machine_mismatch", "not_activated",
    "machine_rebind_required",
})


def _license_is_transport_failure(exc: BaseException) -> bool:
    """只有“没拿到服务器答复”才算网络问题；服务器明确拒绝永远不算。"""
    if str(getattr(exc, "error_code", "") or "") in _LICENSE_EXPLICIT_REJECTIONS:
        return False
    return getattr(exc, "transport", False) is True


def _license_failure_kind(exc: BaseException) -> str:
    """授权失败分流。只有 rejected 才把客户送回激活页或要求重新确认卡密。

    rejected           服务器明确拒绝（不存在/过期/作废/换机/未激活），或本机没有可用卡密
    unreachable        没拿到服务器答复（断网、VPN、TLS、超时、5xx）
    machine_id         暂时读不到本机硬件信息（可重试）
    endpoint_mismatch  安装包与授权服务不匹配（单独提示重新下载）
    service_error      服务器答了但不是明确拒绝（“服务器繁忙”、限流、未知错误码）、
                       或本机处理时出了意外：可重试，不让客户重填卡密，也不用离线缓存放行
    """
    code = str(getattr(exc, "error_code", "") or "").strip()
    if code in _LICENSE_EXPLICIT_REJECTIONS:
        return "rejected"
    if code == "machine_id_unavailable":
        return "machine_id"
    if code == "auth_endpoint_mismatch":
        return "endpoint_mismatch"
    if getattr(exc, "transport", False) is True:
        return "unreachable"
    if not isinstance(exc, LicenseError) or code:
        return "service_error"
    return "rejected"  # 没有错误码的 LicenseError：本机没保存卡密或卡密格式无效，需要激活


# Windows 本机授权记录的临时状态：不是服务器拒绝，只给“重试”。
_LICENSE_LOCAL_STATE_CODES = frozenset({"LICENSE_STATE_BUSY", "LICENSE_STATE_CHANGED", "LICENSE_SAVE_FAILED"})

_LICENSE_SERVICE_ERROR_TEXT = "授权服务器暂时没有给出明确结果，卡密不需要更换，请稍后重试。"
_MACHINE_ID_UNAVAILABLE_TEXT = "暂时读不到本机硬件信息，请稍后重试；卡密不需要更换。"


def _license_customer_error(exc: BaseException, *, support_id: str = "") -> dict[str, Any]:
    """把授权异常归成客户能看懂的错误；网络失败绝不提示重输卡密。"""
    detail_code = str(getattr(exc, "detail_code", "") or "")
    request_id = str(getattr(exc, "request_id", "") or "")
    kind = _license_failure_kind(exc)
    if kind == "unreachable":
        return customer_error_payload("LICENSE_SERVICE_UNREACHABLE", support_id=support_id,
                                      request_id=request_id, detail_code=detail_code)
    if kind == "service_error":
        # Windows 本机授权文件被占用、刚被更换、没保存上：沿用各自的说明（都写明卡密没有问题、可重试）。
        local_code = str(getattr(exc, "error_code", "") or "").strip().upper()
        if local_code in _LICENSE_LOCAL_STATE_CODES:
            return customer_error_payload(local_code, support_id=support_id,
                                          request_id=request_id, detail_code=detail_code)
        return customer_error_payload("LICENSE_SERVICE_ERROR", support_id=support_id,
                                      request_id=request_id, detail_code=detail_code)
    code = str(getattr(exc, "error_code", "") or "").strip()
    if not code:
        code = "BAD_REQUEST" if "格式" in str(exc) else "SERVER_ERROR"
    return customer_error_payload(code, str(exc), support_id=support_id,
                                  request_id=request_id, detail_code=detail_code)


def _license_start_failure(exc: BaseException) -> tuple[str, int]:
    """下载、分轨开始前的授权失败：只有服务器明确拒绝（或本机没卡密）才是 LICENSE_REQUIRED。"""
    kind = _license_failure_kind(exc)
    if kind == "unreachable":
        return "LICENSE_SERVICE_UNREACHABLE", 503
    if kind == "machine_id":
        return "MACHINE_ID_UNAVAILABLE", 503
    if kind == "service_error":
        return "LICENSE_SERVICE_ERROR", 503
    return "LICENSE_REQUIRED", 403


_STEM_LICENSE_MESSAGES = {
    "LICENSE_SERVICE_UNREACHABLE": "卡密没有问题，暂时连不上授权服务器，请检查网络或 VPN 后再开始分轨。",
    "MACHINE_ID_UNAVAILABLE": "暂时读不到本机硬件信息，请稍后重试分轨；卡密不需要更换。",
    "LICENSE_SERVICE_ERROR": "授权服务器暂时没有给出明确结果，请稍后重试分轨；卡密不需要更换。",
    "LICENSE_REQUIRED": "请先激活风聆或检查卡密有效期，再开始分轨。",
}


def _record_license_error(exc: BaseException, customer_error: dict[str, Any]) -> None:
    """诊断包里的 lastLicenseError：只记白名单字段，不记地址和卡密。"""
    try:
        write_json(LAST_LICENSE_ERROR_FILE, {
            **customer_error,
            "detailCode": str(getattr(exc, "detail_code", "") or "")[:64],
            "route": str(getattr(exc, "route", "") or "")[:32],
            "time": now_text(),
        })
    except Exception:
        pass


def _license_preflight_error(exc: BaseException, *, support_id: str = "") -> "UploadPreflightError":
    """上传、开始任务前的授权失败：网络问题与卡密问题分开提示。"""
    kind = _license_failure_kind(exc)
    if kind == "machine_id":
        error = UploadPreflightError(
            "MACHINE_ID_UNAVAILABLE",
            _MACHINE_ID_UNAVAILABLE_TEXT,
            "retry",
            detail=repr(exc),
            support_id=support_id,
        )
    elif kind == "service_error":
        error = UploadPreflightError(
            "LICENSE_SERVICE_ERROR",
            _LICENSE_SERVICE_ERROR_TEXT,
            "retry",
            detail=repr(exc),
            support_id=support_id,
            detail_code=str(getattr(exc, "detail_code", "") or ""),
        )
    elif kind == "unreachable":
        error = UploadPreflightError(
            "LICENSE_SERVICE_UNREACHABLE",
            "卡密没有问题，暂时连不上授权服务器，请检查网络或 VPN 后重试。",
            "retry",
            detail=repr(exc),
            support_id=support_id,
            detail_code=str(getattr(exc, "detail_code", "") or ""),
        )
    else:
        error = UploadPreflightError(
            "LICENSE_RECHECK_REQUIRED",
            "软件授权需要重新确认，请先重新激活或联系客服。",
            "license-help",
            detail=repr(exc),
            support_id=support_id,
        )
    try:
        _record_license_error(exc, error.payload()["customerError"])
    except Exception:
        pass
    return error


# ── 自动更新 ────────────────────────────────────────────────────────────────
# 后台检查双架构通道；用户点“一键更新”后下载到 Application Support，完成
# SHA256 / Bundle ID / 版本 / 架构 / Developer ID / Gatekeeper 全校验，再由
# App 外部 helper 退出旧进程、原位替换、失败回滚并重新打开。
_UPDATE_STATE: dict[str, Any] = {
    "checked": False,
    "hasUpdate": False,
    "installing": False,
    "progress": 0,
    "phase": "",
    "installError": "",
}
_UPDATE_LOCK = threading.Lock()
_AUTO_UPDATE_THREAD: Optional[threading.Thread] = None


def _parse_version(v: str) -> tuple:
    """把 '1.2.10' 之类解析成可比较的整数元组；无法解析的段当 0。"""
    parts = re.findall(r"\d+", str(v or ""))
    return tuple(int(p) for p in parts) if parts else (0,)


def _version_lt(a: str, b: str) -> bool:
    """a < b ？用于判断当前版本是否落后于服务端 latest。"""
    va, vb = _parse_version(a), _parse_version(b)
    n = max(len(va), len(vb))
    va += (0,) * (n - len(va))
    vb += (0,) * (n - len(vb))
    return va < vb


def _update_arch(machine: Optional[str] = None) -> str:
    """把 macOS 运行架构归一化为更新服务使用的两条固定通道。"""
    raw = str(machine if machine is not None else platform.machine()).strip().lower()
    if raw in {"x86_64", "amd64", "i386", "i686"}:
        return "x86_64"
    if raw in {"arm64", "aarch64"}:
        return "arm64"
    # 当前只发布 Apple/Intel 两种 Mac 包。未知的新架构先落到 Apple 通道，
    # 服务器仍会返回 arch，客户端下方的匹配校验会阻止真正的串包提示。
    return "arm64"


def _update_request_url(base: str, machine: Optional[str] = None) -> str:
    query = urllib.parse.urlencode({"platform": "mac", "arch": _update_arch(machine)})
    return base.rstrip("/") + "/api/update?" + query


def _check_update_once() -> dict[str, Any]:
    """拉一次 /api/update 并返回状态；自动检查失败静默，手动检查可直接展示结果。"""
    try:
        base = channel_config.UPDATE_API_URL
        client_arch = _update_arch()
        url = _update_request_url(base)
        # User-Agent 必须 ASCII（urllib 用 latin-1 编码 header），APP_NAME 含中文不能直接用
        req = urllib.request.Request(url, method="GET",
                                     headers={"Accept": "application/json",
                                              "User-Agent": f"FenglingStudio-mac-{client_arch}/{UPDATE_APP_VERSION}"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            raw = resp.read().decode("utf-8", "replace")
        info = json.loads(raw) if raw else {}
        latest = str(info.get("latest_version") or "").strip()
        force_min = str(info.get("force_min_version") or "").strip()
        # 服务端可能分平台返回 mac 专用地址；否则退回通用 download_url
        download_url = str(info.get("download_url_mac") or info.get("mac_url") or info.get("download_url") or "").strip()
        notes = str(info.get("notes") or "").strip()
        package_sha256 = str(info.get("sha256") or "").strip().upper()
        server_arch = str(info.get("arch") or "").strip().lower()
        arch_matches = not server_arch or server_arch == client_arch
        # 只认 Mac 能装的包（.dmg/.pkg/.zip/.app）。服务端现在给的是 Win .exe → Mac 版不提示（免得下个 exe 没用）
        _mac_pkg = download_url.lower().split("?")[0].endswith((".dmg", ".pkg", ".zip", ".app"))
        has_update = bool(latest) and _version_lt(UPDATE_APP_VERSION, latest) and _mac_pkg and arch_matches
        force = bool(force_min) and _version_lt(UPDATE_APP_VERSION, force_min)
        with _UPDATE_LOCK:
            _UPDATE_STATE.update({
                "checked": True,
                "hasUpdate": has_update,
                "force": force,
                "current": UPDATE_APP_VERSION,
                "latest": latest,
                "downloadUrl": download_url,
                "sha256": package_sha256,
                "notes": notes,
                "arch": client_arch,
                "serverArch": server_arch,
                "error": "" if arch_matches else "更新服务器返回了不匹配的芯片版本，已停止下载。",
            })
        if has_update:
            log(f"[更新] 发现新版本 v{latest}（当前 v{UPDATE_APP_VERSION}），下载地址：{download_url}")
        return update_status_payload()
    except Exception as exc:
        # 失败静默：只留一条 log，绝不影响主流程
        try:
            log(f"[更新] 检查更新失败（忽略）：{exc}")
        except Exception:
            pass
        with _UPDATE_LOCK:
            _UPDATE_STATE.update({
                "checked": True,
                "hasUpdate": False,
                "current": UPDATE_APP_VERSION,
                "arch": _update_arch(),
                "error": "暂时无法连接更新服务器，请稍后重试。",
            })
        return update_status_payload()


def start_update_check() -> None:
    """启动一个后台守护线程做一次更新检查。任何异常都吞掉。
    体验版/内测版在 build_config 置 BUILD_DISABLE_AUTO_UPDATE=True 后完全跳过，
    不请求更新服务器，也不会被正式版覆盖。"""
    if compat.IS_WINDOWS:
        # Windows 版的更新通道（exe 安装包）还没接；在那之前不去读 Mac 的更新源。
        log("[更新] Windows 版暂未接入自动更新")
        return
    try:
        import build_config  # engine 内置模块，缺失时按正式版行为继续
        if getattr(build_config, "BUILD_DISABLE_AUTO_UPDATE", False):
            log("[更新] 本构建已禁用自动更新（体验版）")
            return
    except SystemExit:
        raise
    except Exception:
        pass
    try:
        threading.Thread(target=_check_update_once, daemon=True).start()
    except Exception:
        pass


def update_status_payload() -> dict[str, Any]:
    with _UPDATE_LOCK:
        payload = dict(_UPDATE_STATE)
    payload["updateRecovery"] = update_recovery_status()
    return payload


def update_recovery_status(*, include_log: bool = False) -> dict[str, Any]:
    state = auto_updater.read_recovery_state(DATA_ROOT, include_log=include_log)
    if state.get("pending"):
        state.update(errorCode="UPDATE_RECOVERY_PENDING",
                     message="更新已暂停：上次更新恢复尚未完成。为保护应用，已停止继续覆盖；请勿删除应用副本或反复安装。复制更新排障信息并联系客服。")
    return state


def _set_update_state(**changes: Any) -> dict[str, Any]:
    with _UPDATE_LOCK:
        _UPDATE_STATE.update(changes)
        return dict(_UPDATE_STATE)


def _update_download_hint(done: int, total: int, speed: float, elapsed: float) -> str:
    """#60：下载阶段补一句剩余时间；网速很慢时说明还在继续，不吓人。"""
    if elapsed < 3 or speed <= 0:
        return ""
    hint = ""
    if total > done:
        seconds = int((total - done) / speed + 0.999)
        hint = f" · 还需约 {max(1, round(seconds / 60))} 分钟" if seconds >= 90 else f" · 还需约 {max(1, seconds)} 秒"
    if elapsed >= 8 and speed < 300 * 1024:
        hint += "\n网络较慢，正在继续下载，可以先做别的，别关软件"
    return hint


_UPDATE_CANCEL = threading.Event()


def cancel_update_download() -> dict[str, Any]:
    with _UPDATE_LOCK:
        if not _UPDATE_STATE.get("cancelable"):
            return {"ok": False, "message": "更新正在验证或安装，不能中途取消，请稍候。"}
        _UPDATE_CANCEL.set()
        return {"ok": True, "message": "正在停止下载，当前版本不会改动。"}


def _auto_update_worker(info: dict[str, Any], current_app: Path) -> None:
    """下载、校验、准备新 App；全部通过后才启动外部覆盖 helper。"""
    latest = str(info.get("latest") or "").strip()
    arch = str(info.get("arch") or _update_arch()).strip().lower()
    url = str(info.get("downloadUrl") or "").strip()
    expected_sha256 = str(info.get("sha256") or "").strip()
    work_dir: Optional[Path] = None
    try:
        _set_update_state(
            installing=True,
            progress=1,
            phase="正在准备更新",
            installError="",
            readyToRestart=False,
            cancelable=True,
        )
        work_dir = auto_updater.make_work_dir(DATA_ROOT, latest)
        package_suffix = Path(urllib.parse.urlparse(url).path).suffix.lower()
        if package_suffix not in {".dmg", ".zip"}:
            raise auto_updater.UpdateError("当前更新包格式不支持自动安装。")
        # 相同清单使用同一私有缓存，显式重试可续传；不同 SHA 不会拼接。
        cache = DATA_ROOT / "updater" / "download-cache"
        cache.mkdir(parents=True, exist_ok=True)
        os.chmod(cache, 0o700)
        package = cache / (auto_updater.normalize_sha256(expected_sha256) + package_suffix)
        started = time.monotonic()
        first_done = [None]

        def on_progress(done: int, total: int) -> None:
            if first_done[0] is None:
                first_done[0] = done
            elapsed = time.monotonic() - started
            speed = max(0, done - first_done[0]) / max(.1, elapsed)
            if total > 0:
                percent = min(68, max(2, int(done * 68 / total)))
                message = f"正在下载更新 · {done / 1048576:.1f} / {total / 1048576:.1f} MB"
            else:
                percent = min(68, 2 + int(done / (2 * 1024 * 1024)))
                message = f"正在下载更新 · {round(done / 1024 / 1024, 1)} MB"
            message += f" · {speed / 1024:.0f} KB/s" + _update_download_hint(done, total, speed, elapsed)
            _set_update_state(progress=percent, phase=message)

        auto_updater.download_package(url, package, expected_sha256, progress=on_progress,
            cancel_event=_UPDATE_CANCEL, state=lambda message: _set_update_state(phase=message))
        with _UPDATE_LOCK:
            if _UPDATE_CANCEL.is_set():
                raise auto_updater.UpdateError("已取消更新，当前版本未改动。")
            _UPDATE_STATE.update(cancelable=False, progress=72, phase="正在验证苹果签名和芯片版本")
        staged_app, verification = auto_updater.stage_update_app(
            package,
            work_dir,
            expected_version=latest,
            expected_arch=arch,
        )
        staged_family = manual_upgrade.bundle_family(staged_app)
        if not staged_family:
            raise auto_updater.UpdateError("更新包缺少完整的软件身份，已停止安装。")
        _set_update_state(progress=94, phase="验证通过，正在准备覆盖安装")
        launch = auto_updater.launch_installer(
            current_app=current_app,
            staged_app=staged_app,
            work_dir=work_dir,
            pid_to_stop=os.getpid(),
            expected_version=latest,
            expected_port=PORT,
            expected_family=staged_family,
        )
        _set_update_state(
            installing=True,
            progress=100,
            phase="即将自动重启并完成更新",
            readyToRestart=True,
            verification=verification,
            targetApp=launch.get("targetApp") or "",
            installLog=launch.get("logFile") or "",
        )
        log(f"[更新] v{latest} 已通过完整校验，外部安装器已启动：{launch.get('helperPid')}")
    except Exception as exc:
        message = str(exc) or "自动更新失败，已保留当前版本。"
        _set_update_state(
            installing=False,
            progress=0,
            phase="",
            readyToRestart=False,
            installError=message,
            cancelable=False,
        )
        log(f"[更新] 自动更新失败，当前版本未改动：{exc!r}")


def start_auto_update() -> dict[str, Any]:
    # 与下载启动共用一把短锁，避免“刚检查空闲就启动下载”的竞态。
    with _DOWNLOAD_ACTIVITY_LOCK:
        if _library_delete_running:
            raise RuntimeError("正在核对歌曲删除结果，请稍后再更新。")
        if _app_closing:
            raise RuntimeError("软件正在退出，请重新打开后再更新。")
        if download_job_running():
            raise RuntimeError("正在下载歌曲，请完成或取消下载后再更新。")
        if stem_activity_busy():
            raise RuntimeError("正在上传分轨歌曲、取回音轨或导出，请等当前步骤完成后再更新。")
        return _start_auto_update_without_download()


def _start_auto_update_without_download() -> dict[str, Any]:
    """启动一键更新；上传中、开发环境、元数据不完整时拒绝执行。"""
    global _AUTO_UPDATE_THREAD
    recovery = update_recovery_status()
    if recovery.get("pending"):
        raise RuntimeError(recovery["message"])
    if sys.platform != "darwin":
        raise RuntimeError("自动更新仅支持 macOS 客户端。")
    with job_lock:
        if (current_job and current_job.running) or _job_starting:
            raise RuntimeError("正在上传歌曲，请上传完成后再更新。")
    info = update_status_payload()
    if not info.get("hasUpdate"):
        raise RuntimeError("当前没有可安装的新版本。")
    if not str(info.get("sha256") or "").strip():
        raise RuntimeError("更新信息缺少文件校验值，请稍后再试。")
    current_app = auto_updater.current_app_bundle()
    if current_app is None:
        raise RuntimeError("当前是开发调试环境，不能覆盖安装；请使用正式版测试更新。")
    with _UPDATE_LOCK:
        if _AUTO_UPDATE_THREAD is not None and _AUTO_UPDATE_THREAD.is_alive():
            return dict(_UPDATE_STATE)
        _UPDATE_CANCEL.clear()
        _AUTO_UPDATE_THREAD = threading.Thread(
            target=_auto_update_worker,
            args=(dict(info), current_app),
            daemon=True,
            name="fengling-auto-update",
        )
        _AUTO_UPDATE_THREAD.start()
    return update_status_payload()


# 服务端歌词转换支持的全部模式（与 auth_server.py lyrics_convert() 白名单一致）
SERVER_LYRICS_MODES = {
    "homophone", "mandarin_pinyin", "pinyin", "cantonese_pinyin",
    "english_soundalike", "fetch_lyrics", "structure_lyrics", "prompt_generate",
}
# 本地兜底 lyrics_converter 支持的模式（其余模式服务端不可用时无法本地转换）
LOCAL_LYRICS_MODES = {"mandarin_pinyin", "pinyin", "cantonese_pinyin", "prompt_generate"}


def _lyrics_convert_server(mode: str, lyrics: str, song_title: str = "") -> str:
    """调服务端 /api/lyrics/convert 做歌词转换，成功返回结果字符串，失败抛异常。

    请求体字段名严格对齐 auth_server.py lyrics_convert()：
      license_key / machine_id / machine_label / mode / lyrics / song_title
    服务端成功响应形如 {"ok": True, "result": "...", "mode": "...", ...}。
    """
    if license_client is None:
        raise LicenseError("授权模块未就绪，请联系客服。")
    key = ""
    mid = ""
    label = ""
    try:
        key = license_client.current_license_key() or ""
    except Exception:
        key = ""
    try:
        mid = license_client.machine_id() or ""
    except Exception:
        mid = ""
    try:
        label = license_client.machine_label() or ""
    except Exception:
        label = ""
    if not key:
        raise LicenseError("尚未激活，无法使用服务端歌词转换。")

    base = PRIVATE_LICENSE_API_URL
    url = base + "/api/lyrics/convert"
    body = {
        "license_key": key,
        "machine_id": mid,
        "machine_label": label,
        "mode": mode,
        "lyrics": lyrics,
        "song_title": song_title,
    }
    data = json.dumps(body, ensure_ascii=True).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        raw = resp.read().decode("utf-8", "replace")
    obj = json.loads(raw) if raw else {}
    if not isinstance(obj, dict) or not obj.get("ok"):
        msg = ""
        if isinstance(obj, dict):
            msg = str(obj.get("message") or "")
        raise RuntimeError(msg or "服务端歌词转换失败。")
    result = str(obj.get("result") or "")
    # structure_lyrics 可能带 output_result；本客户端只用单框，直接返回 result
    return result


APP_NAME = "风聆Studio"
# [2026-07-19 版本号修复] 以下两个版本号必须与 packaging 打包传入的 VERSION 保持一致。
# 原硬编码 1.0.4 导致诊断报告显示旧版本，且 UPDATE_APP_VERSION 作为自动更新比较
# 基准会让 1.0.5 客户端陷入无限更新循环。build_app_bundle.sh 构建时会自动断言一致。
APP_VERSION = "5.0.3"
# 自动更新用的对外发布版本号（与 auth_server /api/update 的 latest_version 比对）。
# 与授权模块自己的版本号分开，改这个不影响卡密流程。
UPDATE_APP_VERSION = "5.0.3"
HOST = "127.0.0.1"


def _build_default_port() -> int:
    # 默认端口读当前构建配置 BUILD_DEFAULT_PORT；不同正式分发系列
    # 使用不同端口。JINYIN_PORT 仍优先，源码环境异常时回退 23940。
    try:
        import build_config
        return int(getattr(build_config, "BUILD_DEFAULT_PORT", 23940))
    except Exception:
        return 23940


PORT = int(os.environ.get("JINYIN_PORT") or _build_default_port())
RESOURCE_ROOT = Path(__file__).resolve().parent
BACKEND = RESOURCE_ROOT / "dev_backend.py"
BASE_DATA_ROOT = channel_config.BASE_DATA_ROOT
DATA_ROOT = channel_config.DATA_ROOT
AUTH_SCOPE = channel_config.AUTH_SCOPE
AUTH_DIR = channel_config.AUTH_DIR
TOKEN_FILE = AUTH_DIR / "current_browser_token.json"
TOKEN_CAPTURE_BLOCK_FILE = AUTH_DIR / "token_capture_block.json"
BROWSER_BRIDGE_FILE = AUTH_DIR / "browser-bridge.json"
IN_APP_SECRET_FILE = AUTH_DIR / "in-app-secret"
os.environ["SUNO_TOKEN_FILE"] = str(TOKEN_FILE)
TOKEN_STALE_AFTER_MS = int(os.environ.get("SUNO_TOKEN_STALE_AFTER_MS", str(50 * 60 * 1000)))
CLEANUP_REQUEST_FILE = DATA_ROOT / "evidence/network/uploaded_slice_cleanup_request.json"
LAST_LICENSE_ERROR_FILE = DATA_ROOT / "evidence/network/last_license_error.json"
LAST_SUPPORT_EVENT_FILE = DATA_ROOT / "evidence/network/last_support_event.json"
LAST_DOWNLOAD_EVENT_FILE = DATA_ROOT / "evidence/network/last_download_event.json"
HISTORY_FILE = DATA_ROOT / "upload_history.json"
UPLOAD_DIR = DATA_ROOT / "uploads"
RUN_DIR = DATA_ROOT / "derived/auto_recut_run"
LOG_FILE = DATA_ROOT / "logs/web_app.log"
SUPPORT_DIR = DATA_ROOT / "support"
RUNTIME_DIR = DATA_ROOT / "runtime"
RUNTIME_INSTANCE_FILE = RUNTIME_DIR / f"instance-{PORT}.json"
INSTANCE_ID = uuid.uuid4().hex
SHUTDOWN_TOKEN = secrets.token_urlsafe(32)
DOWNLOAD_CLIENT_TOKEN = secrets.token_urlsafe(32)
STEM_CLIENT_TOKEN = secrets.token_urlsafe(32)
_DOWNLOAD_ACTIVITY_LOCK = threading.RLock()
_library_delete_running = False


@contextmanager
def library_delete_activity():
    global _library_delete_running
    with _DOWNLOAD_ACTIVITY_LOCK:
        if (_app_closing or _library_delete_running or upload_job_running()
                or download_job_running() or stem_activity_busy() or _cleanup_running):
            raise suno_library.LibraryError("LIBRARY_BUSY")
        with _UPDATE_LOCK:
            if _UPDATE_STATE.get("installing") or (_AUTO_UPDATE_THREAD and _AUTO_UPDATE_THREAD.is_alive()):
                raise suno_library.LibraryError("LIBRARY_BUSY")
        _library_delete_running = True
    try:
        yield
    finally:
        with _DOWNLOAD_ACTIVITY_LOCK:
            _library_delete_running = False
_UPLOAD_LAUNCH_LOCK = threading.RLock()
_download_manager = None
_suno_library_manager = None
_download_starting = False
_download_receipt_lock = threading.RLock()
_download_receipts: dict[str, dict[str, Any]] = {}
_DOWNLOAD_RECEIPT_TTL = 15 * 60
_DOWNLOAD_RECEIPT_LIMIT = 128
_DOWNLOAD_PENDING_RECEIPT_LIMIT = 16
_app_closing = False
_app_shutdown_lease_id = ""
_app_shutdown_deadline = 0.0
_APP_SHUTDOWN_LEASE_SECONDS = 45.0
_stem_servers = weakref.WeakSet()


def _prune_download_receipts() -> None:
    """Called under the receipt lock; never evict an unfinished request."""
    now = time.monotonic()
    completed = [(key, row) for key, row in _download_receipts.items() if row["state"] == "done"]
    completed.sort(key=lambda item: item[1]["finishedAt"])
    for index, (key, row) in enumerate(completed):
        if now - row["finishedAt"] >= _DOWNLOAD_RECEIPT_TTL or index < len(completed) - _DOWNLOAD_RECEIPT_LIMIT:
            _download_receipts.pop(key, None)


def _download_request_receipt(request_id: str, not_after: int = 0) -> dict[str, Any]:
    with _download_receipt_lock:
        _prune_download_receipts()
        row = _download_receipts.get(request_id)
        if row is None:
            # New clients attach the same admission deadline to the write and
            # every receipt query. Once it expires, a delayed write can no
            # longer start, even if the terminal receipt was already pruned.
            # This does NOT assert whether an earlier download succeeded.
            if not_after and time.time() * 1000 >= not_after:
                return {"state": "expired", "requestId": request_id}
            return {"state": "unknown", "requestId": request_id}
        receipt = {"state": row["state"], "requestId": request_id}
        if row["state"] == "done":
            receipt.update(statusCode=row["statusCode"], result=json.loads(row["resultJson"]))
        return receipt


def stem_activity_busy() -> bool:
    for server in list(_stem_servers):
        if getattr(server, "_stem_operations", 0):
            return True
        jobs = getattr(server, "stem_jobs", None)
        if jobs is not None:
            check = getattr(jobs, "activity_busy", None)
            if check() if callable(check) else jobs.snapshot().get("busy", False):
                return True
    return False


def reserve_stem_activity(server, *, exclusive=False):
    """Reserve before launching work; never hold the shared lock during network I/O."""
    from stem_jobs import JobError
    with _DOWNLOAD_ACTIVITY_LOCK:
        _stem_servers.add(server)
        if _library_delete_running:
            raise JobError("BUSY", "正在核对歌曲删除结果，请稍候再操作。")
        if _app_closing:
            raise JobError("APP_CLOSING", "软件正在退出，请重新打开后再处理分轨。")
        with _UPDATE_LOCK:
            updating = bool(_UPDATE_STATE.get("installing")) or bool(
                _AUTO_UPDATE_THREAD is not None and _AUTO_UPDATE_THREAD.is_alive())
        if updating:
            raise JobError("UPDATE_BUSY", "软件正在更新，请完成更新后再处理分轨。")
        if exclusive and getattr(server, "_stem_operations", 0):
            raise JobError("BUSY", "分轨文件正在处理或保存，请稍候再操作。")
        server._stem_operations = getattr(server, "_stem_operations", 0) + 1
    released = False
    def release():
        nonlocal released
        with _DOWNLOAD_ACTIVITY_LOCK:
            if not released:
                server._stem_operations -= 1
                released = True
    return release


@contextmanager
def stem_activity(server, *, exclusive=False):
    release = reserve_stem_activity(server, exclusive=exclusive)
    try:
        yield
    finally:
        release()


def _stem_client_gone_errors():
    """WebView2 cancelling a preview on Windows usually raises WinError 10053
    (ConnectionAbortedError). Treat it as a client disconnect there; Mac unchanged."""
    if compat.IS_WINDOWS:
        return (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)
    return (BrokenPipeError, ConnectionResetError)


def current_stem_workspace(server):
    jobs = getattr(server, "stem_jobs", None)
    return (jobs.workspace if jobs.snapshot().get("state") == "ready" else None) if jobs is not None else getattr(server, "stem_workspace", None)


def stem_exports(server):
    from stem_runtime import StemExports
    with _DOWNLOAD_ACTIVITY_LOCK:
        if getattr(server, "stem_exports", None) is None:
            server.stem_exports = StemExports(lambda: reserve_stem_activity(server, exclusive=True),
                                              lambda: current_stem_workspace(server))
        return server.stem_exports


def _stem_credentials():
    from stem_jobs import JobError
    if TOKEN_CAPTURE_BLOCK_FILE.exists():
        raise JobError("LOGIN_REQUIRED", "当前已断开连接，请重新连接 Suno 原账号。")
    data = read_json(TOKEN_FILE, {}) or {}
    if not isinstance(data, dict):
        data = {}
    token = str(data.get("token") or "")
    subject = str(data.get("accountSubject") or "")
    valid, _ = _valid_login_token(token)
    try:
        schema = int(data.get("authSchema") or 0)
    except (TypeError, ValueError):
        schema = 0
    if not valid or not subject or subject != _jwt_subject(token) or schema < 3:
        raise JobError("LOGIN_REQUIRED", "请先在风聆中重新连接 Suno，再打开分轨与伴奏。")
    return {"account_id": subject, "token": token, "device_id": str(data.get("deviceId") or "")}


def _stem_components():
    from stem_jobs import JobError
    try:
        ffmpeg = _preflight_ffmpeg()
        probe = ffmpeg.with_name(compat.exe_name("ffprobe"))
        if not probe.is_file() or not os.access(probe, os.X_OK):
            raise ValueError()
        return ffmpeg, probe
    except Exception:
        raise JobError("RUNTIME_MISSING", "缺少音频处理组件，请重新安装最新版；已有分轨结果保留。") from None


def _stem_identity_path() -> Path:
    """Use only this channel's exact auth file, without following symlinks.

    X's data lives under editions/, but its auth directory remains a sibling
    under BASE_DATA_ROOT/auth/. DATA_ROOT is not an identity-path boundary.
    """
    path, root = Path(TOKEN_FILE), Path(BASE_DATA_ROOT)
    expected_dir = root / "auth" / AUTH_SCOPE
    if Path(AUTH_DIR) != expected_dir or path != expected_dir / "current_browser_token.json":
        raise ValueError("unexpected identity path")
    for parent in (path, *path.parents):
        if parent.is_symlink():
            raise ValueError("symlink identity path")
        if parent == root:
            break
    return path


def _stem_local_owner() -> str:
    """A paired, channel-local owner for completed files, never cloud authority.

    Expiry alone does not revoke a persisted browser pairing. A parsed JWT on
    its own, internal-email legacy login, logout or cleared identity never pass.
    """
    import stat
    try:
        if TOKEN_CAPTURE_BLOCK_FILE.exists():
            return ""
        path = _stem_identity_path()
        fd = compat.os_open(path, os.O_RDONLY | compat.O_NOFOLLOW | compat.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
                return ""
            data = json.loads(stream.read(65537))
        if (not isinstance(data, dict) or type(data.get("authSchema")) is not int
                or data["authSchema"] < 3 or data.get("authKind") != "paired-browser"):
            return ""
        subject, token = data.get("accountSubject"), data.get("token")
        if (not isinstance(subject, str) or not 0 < len(subject) <= 256
                or not isinstance(token, str) or subject != _jwt_subject(token)
                or not _browser_bridge.account_matches_key(data.get("browserClientKey"), subject)):
            return ""
        if TOKEN_CAPTURE_BLOCK_FILE.exists():
            return ""
        return subject
    except (OSError, ValueError, TypeError):
        return ""


def initialize_stems(server):
    from stem_runtime import StemRuntime
    server.stem_jobs = StemRuntime(DATA_ROOT / "stem-tasks", _stem_credentials, _stem_components,
                                  local_identity=_stem_local_owner)
    server.stem_save_lock = threading.Lock()
    server.stem_require_license = True
    # 分轨完成提示音的领取记录（#57）：单独一个小文件，不碰分轨任务账本。
    from stem_sound import StemSoundClaims
    server.stem_sound_claims = StemSoundClaims(DATA_ROOT / "stem-sound-claims.json")
    # Normal startup must expose the same coordination path as local trials.
    # Construction is inert: license, paired profile/account, explicit helper
    # capability and the durable one-shot journal still gate every operation.
    from stem_web_bridge import StemWebBridge
    server.stem_web_handoff = StemWebBridge(require_single_submit=compat.IS_WINDOWS)
    if compat.IS_WINDOWS:
        # Fixed-format export diagnostics ([stem-export]/[stem-cleanup]), no paths.
        import stem_workspace
        stem_workspace.set_diagnostic_sink(log)
    with _DOWNLOAD_ACTIVITY_LOCK:
        _stem_servers.add(server)


def download_manager():
    """下载使用独立任务与暂存目录，不参与上传历史及碎片清理。"""
    global _download_manager
    with _DOWNLOAD_ACTIVITY_LOCK:
        if _download_manager is None:
            _download_manager = suno_download_jobs.BatchDownloadManager(
                work_root=DATA_ROOT / "download-work",
                output_dir=Path.home() / "Downloads" / "风聆Studio",
                ffmpeg=_preflight_ffmpeg,
                event_callback=record_download_support_event,
                preferences_path=DATA_ROOT / "download_settings.json",
                recovery_path=DATA_ROOT / "download_recovery.json",
            )
        return _download_manager


def download_job_running() -> bool:
    return bool(_download_starting or (
        _download_manager is not None and _download_manager.snapshot().get("running")))


def suno_library_manager():
    """Lazily read the same validated account as stems; no login-file scanning."""
    global _suno_library_manager
    with _DOWNLOAD_ACTIVITY_LOCK:
        if _suno_library_manager is None:
            _suno_library_manager = suno_library.SunoLibrary(_stem_credentials,
                receipt_path=Path(DATA_ROOT) / "library-delete-receipts.json")
        return _suno_library_manager


def suno_library_snapshot():
    # Normal download polling does not read account state or send Suno traffic
    # until the user first asks to sync the library.
    manager = _suno_library_manager
    return manager.snapshot() if manager is not None else {
        "ok": True, "viewId": "", "songs": [], "loading": False, "hasMore": False,
        "nextPage": 0, "cooldownSeconds": 0, "errorCode": "",
        "message": "同步我的 Suno 歌曲，勾选后直接下载。",
    }


def reserve_app_shutdown(*, upload_busy: bool = False, interrupt_tasks_for_install: bool = False) -> str:
    if interrupt_tasks_for_install:
        # Wait for publication of a child already being spawned. Normal quit
        # must still report UPLOAD_BUSY immediately, without waiting for Popen.
        with _UPLOAD_LAUNCH_LOCK:
            return _reserve_app_shutdown(upload_busy=upload_busy, interrupt_tasks_for_install=True)
    return _reserve_app_shutdown(upload_busy=upload_busy)


def _reserve_app_shutdown(*, upload_busy: bool = False, interrupt_tasks_for_install: bool = False) -> str:
    """检查空闲与保留退出在同一锁内完成；拒绝退出时不改变状态。"""
    global _app_closing, _app_shutdown_lease_id, _app_shutdown_deadline
    with _DOWNLOAD_ACTIVITY_LOCK:
        # Even an explicit installer must not interrupt a charged stem request
        # between submission and its durable receipt. Retry once this step ends.
        if _library_delete_running:
            return "LIBRARY_DELETE_BUSY"
        if stem_activity_busy():
            return "STEM_BUSY"
        if not interrupt_tasks_for_install and download_job_running():
            return "DOWNLOAD_BUSY"
        if not interrupt_tasks_for_install and (upload_busy or upload_job_running()):
            return "UPLOAD_BUSY"
        with job_lock:
            if _cleanup_running:
                cancel_online_cleanup()
                return "CLEANUP_BUSY"
        with _UPDATE_LOCK:
            updating = bool(_UPDATE_STATE.get("installing")) or bool(
                _AUTO_UPDATE_THREAD is not None and _AUTO_UPDATE_THREAD.is_alive())
        if updating:
            return "UPDATE_BUSY"
        with _login_state_lock:
            _app_closing = True
            _app_shutdown_lease_id = uuid.uuid4().hex
            _app_shutdown_deadline = time.monotonic() + _APP_SHUTDOWN_LEASE_SECONDS
            _invalidate_in_app_login()
            lease_id = _app_shutdown_lease_id
            deadline = _app_shutdown_deadline
        threading.Thread(
            target=_expire_app_shutdown_reservation,
            args=(lease_id, deadline),
            daemon=True,
        ).start()
        return ""


def _expire_app_shutdown_reservation(lease_id: str, deadline: float) -> None:
    """原生窗口在 reserve 后崩溃时自动解锁，避免后台永久卡在 APP_CLOSING。"""
    global _app_closing, _app_shutdown_lease_id, _app_shutdown_deadline
    while True:
        remaining = max(0.0, deadline - time.monotonic())
        if remaining:
            time.sleep(remaining)
        if not compat.IS_WINDOWS or time.monotonic() >= deadline:
            break
        # Windows timer/clock granularity can wake before the deadline. Never
        # abandon the sole expiry worker and leave APP_CLOSING stuck forever.
        with _DOWNLOAD_ACTIVITY_LOCK:
            if _app_shutdown_lease_id != lease_id or _app_shutdown_deadline != deadline:
                return
    with _DOWNLOAD_ACTIVITY_LOCK:
        if (_app_shutdown_lease_id == lease_id
                and _app_shutdown_deadline == deadline
                and deadline > 0.0
                and time.monotonic() >= deadline):
            _app_closing = False
            _app_shutdown_lease_id = ""
            _app_shutdown_deadline = 0.0


def cancel_app_shutdown_reservation(instance_id: str) -> bool:
    """原生关窗被用户取消时释放保留，只允许当前实例解锁。"""
    global _app_closing, _app_shutdown_lease_id, _app_shutdown_deadline
    with _DOWNLOAD_ACTIVITY_LOCK:
        if instance_id != INSTANCE_ID or not _app_shutdown_lease_id:
            return False
        _app_closing = False
        _app_shutdown_lease_id = ""
        _app_shutdown_deadline = 0.0
        return True


def commit_app_shutdown_reservation(instance_id: str) -> bool:
    """确认真正退出后撤销超时回滚，关闭状态由 shutdown 流程接管。"""
    global _app_shutdown_lease_id, _app_shutdown_deadline
    with _DOWNLOAD_ACTIVITY_LOCK:
        if instance_id != INSTANCE_ID or not _app_closing:
            return False
        _app_shutdown_lease_id = ""
        _app_shutdown_deadline = 0.0
        return True


AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".aif", ".aiff", ".flac"}
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v", ".flv", ".wmv"}
_token_refresh_callback: Optional[Any] = None
_token_disconnect_callback: Optional[Any] = None
_login_state_lock = threading.RLock()
_in_app_login_operation = ""
_in_app_login_generation = 0
_login_cancel_callback: Optional[Any] = None
_browser_bridge = login_security.BrowserBridgeManager(BROWSER_BRIDGE_FILE)
# 0.7.2 取消客户可见的手动修复码入口，统一走软件发起的自动安全配对。
# 0.7.1 把本机请求移到扩展 Service Worker，兼容 Chrome 对 content script
# 跨域与本地网络访问的限制；旧助手会出现“软件明明运行却检测不到”的假离线。
BROWSER_HELPER_LATEST_VERSION = "0.7.6"
# 能在 Suno 2026-11 改版后的歌曲页上自动提交分轨的最低助手版本。
STEM_WEB_UI_HELPER_VERSION = "0.7.6"
BROWSER_HELPER_MIN_VERSION = "0.7.3"
BROWSER_HELPER_RECENT_SECONDS = 12 * 60
# [#46] 助手自报能力必须自带时效窗口，绝不复用版本快照的 seenAt（活 720 秒）：
# 否则“尚未自报”会被当成“已确认”多挂十一分钟，正是界面报绿而功能不可用的根因。
# 与 stem_web_bridge.CAPABILITY_TTL 取同一个 75 秒，助手约 21 秒一轮长轮询，余 3 轮。
BROWSER_HELPER_CAPABILITY_SECONDS = 75
_browser_helper_lock = threading.RLock()
_browser_helper_observation: dict[str, Any] = {}
_browser_helper_instances: dict[str, dict[str, Any]] = {}
# [#46] 助手自报能力的记录位。“从未收到自报”与“明确未自报”必须分开：
# 自报只随 /api/login/helper/action 到达，而该入口要先过 Suno 登录与配对校验，
# 所以没有记录只能解释成未知，既不报绿，也不能据此判定助手离线或不兼容。
_browser_helper_capability_lock = threading.RLock()
_browser_helper_capability_report: dict[str, Any] = {}
_browser_result_lock = threading.RLock()
_browser_result_condition = threading.Condition(_browser_result_lock)
_browser_result_command: dict[str, Any] = {}
_browser_refresh_command: dict[str, Any] = {}
# 最近一次已鉴权的浏览器端登录被拒原因（仅内存、仅展示），见 login_onboarding。
_login_issues = login_onboarding.LoginIssueRecorder()
# 已配对浏览器 Profile 最近一次长轮询的时间（monotonic）。只用于判断“该浏览器里
# 有没有开着 Suno 页面”，决定恢复登录时是否需要先替客户打开 Suno；不参与鉴权。
_paired_helper_polls: dict[str, float] = {}
# Chrome 会把后台标签页的计时器降到约每分钟一次，长轮询间隔可能超过一分钟。
_PAIRED_HELPER_LIVE_SECONDS = 90.0
# 留出余量，避免接近界面网络请求的默认超时。
_REFRESH_OPEN_BROWSER_WAIT_SECONDS = 40.0
_history_lock = threading.RLock()
_log_lock = threading.RLock()
_song_page_followup_lock = threading.RLock()
_song_page_followups: set[str] = set()
_BROWSER_FAMILY_APP_NAMES = {
    "chrome": "Google Chrome",
    "edge": "Microsoft Edge",
}
SUPPORTED_GOOGLE_LOGIN_BROWSERS = frozenset({"Google Chrome", "Microsoft Edge"})
UNSUPPORTED_GOOGLE_LOGIN_MESSAGE = (
    "风聆Studio 的 Google 登录目前支持 Chrome 和 Edge。"
    "请使用 Chrome/Edge 登录，或者选择邮箱登录。"
)
CHROME_DOWNLOAD_URL = "https://www.google.cn/chrome/"
_PREFLIGHT_MIN_FREE_BYTES = 768 * 1024 * 1024
_PREFLIGHT_RUNTIME_CACHE: dict[str, Any] = {"path": "", "checkedAt": 0.0}
_RESULT_COMMAND_TTL_SECONDS = 8.0
_RESULT_LONG_POLL_MAX_SECONDS = 20.0
_RESULT_PROFILE_ACK_WAIT_SECONDS = 5.0
_SONG_PAGE_FOLLOWUP_INTERVAL_SECONDS = 10.0
_SONG_PAGE_FOLLOWUP_MAX_CHECKS = 60
_SONG_PAGE_RESUME_MAX_AGE_SECONDS = 2 * 60 * 60
_LOG_ROTATE_BYTES = 2 * 1024 * 1024
SUPPORT_DIAGNOSTIC_SCHEMA = "FL-SUPPORT-2"
_SUPPORT_PROBE_TIMEOUT_SECONDS = 6.0
_SUPPORT_PROBE_GRACE_SECONDS = 2.0


class UploadPreflightError(RuntimeError):
    """上传尚未启动时可直接给客户的结构化错误。

    detail 只进本地日志，网页只收到人话、单一处理动作和排障编号。
    """

    def __init__(
        self,
        error_code: str,
        message: str,
        action: str,
        *,
        detail: str = "",
        support_id: str = "",
        detail_code: str = "",
    ):
        super().__init__(message)
        self.error_code = str(error_code or "PREFLIGHT_FAILED")
        self.action = str(action or "retry")
        self.detail = str(detail or "")
        self.support_id = str(support_id or _new_support_id())
        self.detail_code = str(detail_code or "")

    def payload(self) -> dict[str, Any]:
        payload = {
            "ok": False,
            "message": str(self),
            "errorCode": self.error_code,
            "action": self.action,
            "supportId": self.support_id,
        }
        payload["customerError"] = customer_error_payload(
            self.error_code,
            str(self),
            support_id=self.support_id,
            detail_code=self.detail_code,
        )
        return payload


def _new_support_id() -> str:
    return "PF-" + time.strftime("%m%d%H%M") + "-" + uuid.uuid4().hex[:6].upper()


def _version_parts(value: Any) -> tuple[int, ...]:
    """把浏览器助手版本转为可比较的数字元组；非法值按 0 处理。"""
    text = str(value or "").strip()
    if not re.fullmatch(r"\d+(?:\.\d+){0,3}", text):
        return (0,)
    return tuple(int(part) for part in text.split("."))


def _version_at_least(value: Any, minimum: Any) -> bool:
    left = _version_parts(value)
    right = _version_parts(minimum)
    width = max(len(left), len(right))
    return left + (0,) * (width - len(left)) >= right + (0,) * (width - len(right))


def _normalize_browser_family(value: Any) -> str:
    family = str(value or "").strip().lower()
    return family if family in _BROWSER_FAMILY_APP_NAMES else ""


def _browser_helper_instance_key(instance_id: Any) -> str:
    """将 Chrome 扩展 ID 变成仅存内存的不透明标识。"""
    value = str(instance_id or "").strip().lower()
    if not re.fullmatch(r"[a-p]{32}", value):
        return "legacy"
    return hashlib.sha256(value.encode("ascii")).hexdigest()[:16]


def _normalize_browser_helper_store_url(value: Any) -> str:
    """规范化正式商店详情页；只宽容无意义的尾斜杠和主机名大小写。"""
    try:
        parsed = urllib.parse.urlsplit(str(value or "").strip())
        invalid = bool(
            parsed.scheme.lower() != "https"
            or (parsed.hostname or "").lower() != "chromewebstore.google.com"
            or parsed.port is not None
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        )
    except Exception:
        return ""
    if invalid:
        return ""
    match = re.fullmatch(
        r"/detail/([A-Za-z0-9._~-]+)/([a-p]{32})/?",
        parsed.path,
    )
    if not match:
        return ""
    return f"https://chromewebstore.google.com/detail/{match.group(1)}/{match.group(2)}"


def _browser_helper_store_extension_id() -> str:
    """从正式商店链接读取固定扩展 ID，不把 ID 下发给客户页面。"""
    mode = str(getattr(channel_config, "BROWSER_HELPER_MODE", "") or "").strip().lower()
    if mode != "store":
        return ""
    url = _normalize_browser_helper_store_url(
        getattr(channel_config, "BROWSER_HELPER_STORE_URL", "")
    )
    return url.rsplit("/", 1)[-1] if url else ""


def _browser_helper_install_kind(instance_id: Any) -> str:
    """只返回 store/manual/unknown，原始扩展 ID 永不落盘或进状态接口。"""
    value = str(instance_id or "").strip().lower()
    if not re.fullmatch(r"[a-p]{32}", value):
        return "unknown"
    expected = _browser_helper_store_extension_id()
    return "store" if expected and hmac.compare_digest(value, expected) else "manual"


def _browser_helper_install_report_allowed(instance_id: Any) -> bool:
    """按构建模式校验助手自报的安装来源，供迁移提示与兼容分流使用。

    扩展 ID 是公开且由请求体自报的字段，不能证明请求来自官方商店扩展，
    因此绝不把本函数当作安全认证。真正的本机身份边界是一次性配对票据、
    每个浏览器 Profile 的随机 clientSecret、账号绑定和 browserClientKey。
    """
    mode = browser_helper_install_mode()
    return mode == "bundled" or (
        mode == "store" and _browser_helper_install_kind(instance_id) == "store"
    )


def _record_browser_helper(
    version: Any, *, current_pairing: bool = False, instance_id: Any = "",
    browser_family: Any = "", pairing_expires_at: Optional[float] = None,
) -> None:
    """只记内存中的助手版本与最后报到时间，不保存浏览器或账号身份。

    ``current_pairing`` 只是一个布尔值：表示助手带来了用户刚生成的
    当次配对票据。它不包含票据、Profile 或账号身份，专门防止
    另一个旧浏览器会话的心跳被误当成本次登录已连接。
    """
    normalized = str(version or "").strip()
    if not re.fullmatch(r"\d+(?:\.\d+){0,3}", normalized):
        return
    normalized_family = _normalize_browser_family(browser_family)
    with _browser_helper_lock:
        now = time.time()
        cutoff = now - BROWSER_HELPER_RECENT_SECONDS
        for key, item in list(_browser_helper_instances.items()):
            if float(item.get("seenAt") or 0.0) < cutoff:
                _browser_helper_instances.pop(key, None)
        # Chrome and Edge may install the exact same store extension ID.
        # Presence/current-pairing observations must not cross browser families.
        instance_key = normalized_family + ":" + _browser_helper_instance_key(instance_id)
        previous_instance = _browser_helper_instances.get(instance_key, {})
        pairing_deadline = (float(pairing_expires_at) if pairing_expires_at is not None
                            else now + login_security.PAIR_TTL_SECONDS) if current_pairing else float(previous_instance.get("pairingExpiresAt") or 0)
        _browser_helper_instances[instance_key] = {
            "version": normalized,
            "seenAt": now,
            "currentPairing": bool((current_pairing or previous_instance.get("currentPairing")) and now < pairing_deadline),
            "pairingExpiresAt": pairing_deadline,
            "browserFamily": normalized_family or str(previous_instance.get("browserFamily") or ""),
            "installKind": _browser_helper_install_kind(instance_id),
        }
        # 本次配对一旦已确认，后到的旧 Profile 普通心跳不得将它降级。
        # 用户再点一次 Google 登录时，_begin_browser_helper_pairing 会重置该状态。
        current_pairing = bool(_browser_helper_instances[instance_key]["currentPairing"])
        observed_family = normalized_family
        _browser_helper_observation.clear()
        _browser_helper_observation.update({
            "version": normalized,
            "seenAt": now,
            "currentPairing": bool(current_pairing),
            "browserFamily": observed_family,
        })


def _begin_browser_helper_pairing(*, reused: bool = False) -> None:
    """开始新一次 Google 登录时作废上一次助手检测。"""
    with _browser_helper_lock:
        if reused:
            return
        _browser_helper_observation.clear()
        _browser_helper_instances.clear()


def dismiss_browser_helper_migration_hint(browser_family: Any = "") -> None:
    """迁移提示展示后移除该浏览器家族的旧手动助手快照。

    快照只负责界面提示，不参与安全判断。客户删除扩展不会通知本机后端，若继续
    保留十二分钟会让提示反复出现；展示一次后先收起，旧助手若仍在运行，它下次
    报到时会再次出现。商店助手快照始终保留，正常连接不受影响。
    """
    target_family = _normalize_browser_family(browser_family)
    with _browser_helper_lock:
        for key, item in list(_browser_helper_instances.items()):
            if item.get("installKind") != "manual":
                continue
            if target_family and _normalize_browser_family(
                item.get("browserFamily")
            ) != target_family:
                continue
            _browser_helper_instances.pop(key, None)
        _browser_helper_observation.clear()


def record_browser_helper_capabilities(bridge_version: Any, reported: Any, *,
                                      target: str = "", account: str = "", browser_family: str = "") -> None:
    """[#46] 记录助手自报能力：版本推导能力 AND 助手自报能力取与。

    只有 ``/api/login/helper/action`` 的 body 带 ``helperCapabilities``，而该入口
    在账号与 browserClientKey 校验之后才会走到这里，所以这份记录只能证明
    “这个已配对助手确实自报了这些能力”，不能反推助手是否在线。
    结果只供 ``/api/status`` 与客服自检展示，不参与任何闸门或鉴权判断。

    ``bridge_version`` 来自配对文件里记下的 helperVersion（_browser_bridge），
    **不是**这条 body 上报的 —— body 只带能力列表，不带版本号。字段名与客服
    文案都必须照此标注来源，否则就是把一个来源不明的数字写成“上报版本”。
    """
    recorded = str(bridge_version or "").strip()
    derived = login_security.helper_capabilities(recorded)
    if isinstance(reported, list) and len(reported) <= 8:
        confirmed = sorted(derived.intersection(
            item for item in reported if isinstance(item, str) and len(item) <= 64))
    else:
        confirmed = []
    with _browser_helper_capability_lock:
        _browser_helper_capability_report.clear()
        _browser_helper_capability_report.update({
            "at": time.time(),
            "target": target, "account": account,
            "browserFamily": _normalize_browser_family(browser_family),
            # 配对记录里的版本号原样保留，不做归一化，也不随 detected 清空。
            "bridgeRecordedVersion": recorded,
            "capabilities": confirmed,
        })


def browser_helper_capability_report(*, target: str = "", account: str = "",
                                    browser_family: str = "", require_context: bool = False) -> dict[str, Any]:
    """[#46] 助手能力三态，只用于展示与客服诊断，不做闸门。

    confirmed = 已自报且在有效期内；missing = 助手确实来过但没自报可用能力；
    unknown = 从未收到自报或自报已过期 —— 未知一律不报绿，也不得据此锁住
    不依赖新能力的旧功能（旧助手的 refresh-login 等仍按版本推导能力放行）。
    """
    with _browser_helper_capability_lock:
        record = dict(_browser_helper_capability_report)
    if require_context and (not target or not account
            or record.get("target") != target or record.get("account") != account
            or record.get("browserFamily") != _normalize_browser_family(browser_family)):
        record = {}
    if not record:
        return {"capabilityState": "unknown", "confirmedCapabilities": [],
                "capabilityAgeSeconds": None, "bridgeRecordedVersion": ""}
    age = max(0.0, time.time() - float(record.get("at") or 0.0))
    capabilities = [str(item) for item in (record.get("capabilities") or [])]
    if age > BROWSER_HELPER_CAPABILITY_SECONDS:
        # 过期只能退回未知：既不谎报已确认，也不谎报不兼容。后台标签页被
        # Chrome 节流时长轮询会被拉长，这里报红会把正常助手说成坏的。
        state, capabilities = "unknown", []
    elif capabilities:
        state = "confirmed"
    else:
        state = "missing"
    return {"capabilityState": state, "confirmedCapabilities": capabilities,
            "capabilityAgeSeconds": round(age, 1),
            "bridgeRecordedVersion": str(record.get("bridgeRecordedVersion") or "")}


def browser_helper_status(browser_family: Any = "") -> dict[str, Any]:
    target_family = _normalize_browser_family(browser_family)
    with _browser_helper_lock:
        now = time.time()
        cutoff = now - BROWSER_HELPER_RECENT_SECONDS
        for key, item in list(_browser_helper_instances.items()):
            if float(item.get("seenAt") or 0.0) < cutoff:
                _browser_helper_instances.pop(key, None)
        observed = dict(_browser_helper_observation)
        instances = [dict(item) for item in _browser_helper_instances.values()]
        if target_family:
            instances = [
                item for item in instances
                if _normalize_browser_family(item.get("browserFamily")) == target_family
            ]
            if _normalize_browser_family(observed.get("browserFamily")) != target_family:
                observed = {}
        instance_count = len(instances)
    compatible_instances = [
        item for item in instances
        if _version_at_least(item.get("version"), BROWSER_HELPER_MIN_VERSION)
    ]
    paired_instances = [
        item for item in compatible_instances
        if item.get("currentPairing") and now < float(item.get("pairingExpiresAt") or 0)
    ]
    preferred = (
        paired_instances
        or compatible_instances
        or instances
        or [observed]
    )
    chosen = max(preferred, key=lambda item: (_version_parts(item.get("version")),
                 item.get("installKind") == "store")) if preferred else {}
    version = str(chosen.get("version") or "")
    seen_at = max([float(item.get("seenAt") or 0.0) for item in instances] or [float(observed.get("seenAt") or 0.0)])
    age = max(0.0, time.time() - seen_at) if seen_at else 0.0
    detected = bool(version and seen_at and age <= BROWSER_HELPER_RECENT_SECONDS)
    compatible = bool(detected and compatible_instances)
    browser_family = _normalize_browser_family(chosen.get("browserFamily"))
    store_installed = bool(detected and any(item.get("installKind") == "store" for item in instances))
    manual_installed = bool(detected and any(item.get("installKind") == "manual" for item in instances))
    store_mode = str(getattr(channel_config, "BROWSER_HELPER_MODE", "") or "").strip().lower() == "store"
    store_version = max((str(item.get("version") or "") for item in instances
                         if item.get("installKind") == "store"), key=_version_parts, default="")
    manual_version = max((str(item.get("version") or "") for item in instances
                          if item.get("installKind") == "manual"), key=_version_parts, default="")
    # Never advise removing the working manual helper in favour of an older
    # store version. Actual detected versions, not delivery mode, decide this.
    migration_required = bool(detected and store_mode and manual_installed
        and store_installed and _version_at_least(store_version, BROWSER_HELPER_LATEST_VERSION)
        and _version_at_least(store_version, manual_version))
    # [1.9.3] migrationRequired 只驱动界面提示，不再作为登录前置硬闸门。
    # 旧助手自报来源只用于迁移提示（426/409），不作为身份凭证；真正鉴权由
    # 一次性配对票据、随机 clientSecret、账号绑定和 browserClientKey 完成。
    # 这些判定与浏览器是否按时发心跳无关，因此后台节流或冻结页不会影响安全性。
    target, account = _stem_web_context()
    paired_family = connected_browser_family()
    report_matches_family = bool(browser_family and paired_family == browser_family
                                 and (not target_family or target_family == paired_family))
    return {
        "detected": detected,
        "version": version if detected else "",
        "compatible": compatible,
        "currentPairing": bool(detected and paired_instances),
        # 旧助手即使已经被判定为“不兼容”，仍应明确告诉界面“需要更新”，
        # 不能让客户误以为只是本次没有检测到。
        "updateAvailable": bool(
            detected
            and (
                migration_required
                or not _version_at_least(version, BROWSER_HELPER_LATEST_VERSION)
            )
        ),
        "latestVersion": BROWSER_HELPER_LATEST_VERSION,
        "minimumVersion": BROWSER_HELPER_MIN_VERSION,
        "ageSeconds": round(age, 1) if detected else 0,
        "duplicateDetected": bool(detected and instance_count > 1),
        "instanceCount": instance_count if detected else 0,
        "storeInstalled": store_installed,
        "manualInstalled": manual_installed,
        "storeVersion": store_version,
        "manualVersion": manual_version,
        "migrationRequired": migration_required,
        # 最近有非商店来源的扩展（旧手动版助手）来抢连接；不含扩展 ID。
        "foreignHelperSeen": foreign_helper_recently_seen(),
        "browserFamily": browser_family if detected else "",
        "browserName": _BROWSER_FAMILY_APP_NAMES.get(browser_family, "") if detected else "",
        "reportedInstallKind": str(chosen.get("installKind") or "unknown") if detected else "unknown",
        # 自报能力必须来自当前账号/浏览器的已验证请求。另一个 Profile 即使
        # 同版本、同扩展 ID、仍有近期心跳，也不能借用此记录报可用。
        **browser_helper_capability_report(
            target=target if detected and report_matches_family else "", account=account,
            browser_family=paired_family, require_context=True),
    }


def current_helper_compatibility(login: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Compose display-only facts for the current account; never change gates."""
    with _login_state_lock:
        # Keep the optional argument for callers, but it may predate a slow
        # self-check or an account switch and is never current login authority.
        login = token_status()
        target, account = _stem_web_context()
        family = connected_browser_family()
        helper = browser_helper_status(family)
        paired = bool(target and account)
        version = _browser_bridge.helper_version_for_key(target) if paired else ""
    # Do not nest activity/runtime locks under the login transaction lock.
    with _DOWNLOAD_ACTIVITY_LOCK:
        servers = list(_stem_servers)
    live_capability = any(
        getattr(server, "stem_web_handoff", None) is not None
        and server.stem_web_handoff.available(target, account)
        for server in servers
    ) if paired else False
    with _login_state_lock:
        # Capability probing runs outside the login lock. Expiry can change
        # without changing the owner; re-read login as well as pairing facts.
        login = token_status()
        current_target, current_account = _stem_web_context()
        current_family = connected_browser_family()
        current_version = (_browser_bridge.helper_version_for_key(current_target)
                           if current_target and current_account else "")
        if (current_target, current_account, current_family, current_version) != (target, account, family, version):
            return helper_compatibility.compatibility_view({}, login, app_version=APP_VERSION)
        return helper_compatibility.compatibility_view(
            helper, login, bound_version=version, bound_pairing=paired,
            known_capabilities=login_security.helper_capabilities(version),
            stem_capable=live_capability, app_version=APP_VERSION)


def set_token_refresh_callback(callback: Optional[Any]) -> None:
    """由 app.py 注册内置登录窗的即时 Clerk token 刷新函数。"""
    global _token_refresh_callback
    _token_refresh_callback = callback


def set_token_disconnect_callback(callback: Optional[Any]) -> None:
    """由 app.py 注册内置登录窗的清 Cookie/停刷新回调。"""
    global _token_disconnect_callback
    _token_disconnect_callback = callback


def set_login_cancel_callback(callback: Optional[Any]) -> None:
    global _login_cancel_callback
    _login_cancel_callback = callback


def _invalidate_in_app_login() -> None:
    """Fence in-flight native HTTP captures, then cancel local capture waiters."""
    global _in_app_login_operation, _in_app_login_generation
    with _login_state_lock:
        _in_app_login_operation = ""
        _in_app_login_generation += 1
        callback = _login_cancel_callback
        if callback is not None:
            try:
                generation = callback()
                if isinstance(generation, int) and not isinstance(generation, bool):
                    _in_app_login_generation = max(_in_app_login_generation, generation)
            except Exception:
                pass


def _runtime_app_bundle() -> str:
    app = auto_updater.current_app_bundle(Path(__file__))
    return str(app or "")


def _write_runtime_instance() -> None:
    """写入仅当前用户可读的本机实例证明，供下一版本安全请求退出。"""
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(RUNTIME_DIR, 0o700)
    except OSError:
        pass
    payload = {
        "pid": os.getpid(),
        "instanceId": INSTANCE_ID,
        "version": APP_VERSION,
        "port": PORT,
        "appBundle": _runtime_app_bundle(),
        "startedAt": int(time.time()),
        "shutdownToken": SHUTDOWN_TOKEN,
    }
    temporary = RUNTIME_INSTANCE_FILE.with_name(
        f".{RUNTIME_INSTANCE_FILE.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    )
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | compat.O_NOFOLLOW
    fd = compat.os_open(temporary, flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, RUNTIME_INSTANCE_FILE)


def _remove_runtime_instance() -> None:
    try:
        current = manual_upgrade._safe_json_file(RUNTIME_INSTANCE_FILE)
        if str(current.get("instanceId") or "") == INSTANCE_ID:
            RUNTIME_INSTANCE_FILE.unlink(missing_ok=True)
    except Exception:
        pass


def _shutdown_after_response(server: ThreadingHTTPServer) -> None:
    time.sleep(0.25)
    shutdown_owned_server(server)
    os.kill(os.getpid(), signal.SIGTERM)

# 产品曾用名（金木火/金银）——改名后数据目录会分裂，首启需把旧目录数据迁到当前 APP_NAME 目录
LEGACY_APP_NAMES = ["金银 Studio", "金木火音乐", "金木火"]


def _migrate_legacy_data_root() -> None:
    """首启迁移：只搬上传历史、已上传音频和清理请求。

    1.3 起绝不迁移旧 Suno 登录态。旧目录可能属于同机的另一位使用者，
    自动复制 Token 会让新安装在无感知的情况下进入旧账号。
    幂等——已存在的目标文件一律不覆盖，可安全重复调用。"""
    try:
        DATA_ROOT.mkdir(parents=True, exist_ok=True)
        for legacy_name in LEGACY_APP_NAMES:
            legacy = Path.home() / "Library" / "Application Support" / legacy_name
            try:
                if not legacy.exists() or legacy.resolve() == DATA_ROOT.resolve():
                    continue
            except Exception:
                continue
            src_hist = legacy / "upload_history.json"
            if src_hist.exists() and not HISTORY_FILE.exists():
                HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_hist, HISTORY_FILE)
            src_uploads = legacy / "uploads"
            if src_uploads.is_dir():
                UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
                for f in src_uploads.iterdir():
                    dst = UPLOAD_DIR / f.name
                    if f.is_file() and not dst.exists():
                        shutil.copy2(f, dst)
            src_cleanup = legacy / "evidence/network/uploaded_slice_cleanup_request.json"
            if src_cleanup.exists() and not CLEANUP_REQUEST_FILE.exists():
                CLEANUP_REQUEST_FILE.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_cleanup, CLEANUP_REQUEST_FILE)
    except Exception:
        pass

job_lock = threading.Lock()
current_job: Optional["Job"] = None
_job_starting = False  # 占位哨兵：从"通过无任务检查"到"current_job 真正赋值"之间置 True，防两个请求同时起任务(TOCTOU)
_cleanup_running = False  # 本地/线上清理与新上传必须在同一把锁下互斥
_cleanup_state_lock = threading.RLock()
_cleanup_state: dict[str, Any] = {}


WINDOWS_THEME_FILE = "windows_theme.css"


def windows_theme_page(page: str, css: str) -> str:
    """Windows 5.0 专用配色（12-12 定方案 B）：给 <html> 打 data-fl-os="windows"，把配色插到 </head> 前。

    只在 Windows 上调用；Mac 页面不经过这里，逐字节不变。页面结构对不上时原样返回，不冒险改坏页面。
    """
    html_tag = '<html lang="zh-CN">'
    if page.count(html_tag) != 1 or page.count("</head>") != 1 or "</style" in css:
        return page
    page = page.replace(html_tag, '<html lang="zh-CN" data-fl-os="windows">', 1)
    return page.replace("</head>", '<style id="flWindowsTheme">\n' + css + "</style>\n</head>", 1)


HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>风聆Studio</title>
  <style>
    :root {
      color-scheme: light;
      --bg: #f6f7fb;
      --panel: rgba(255,255,255,.62);
      --panel-solid: #ffffff;
      --glass-line: rgba(255,255,255,.7);
      --line: rgba(120,110,180,.16);
      --text: #1b1e33;
      --muted: #6b7192;
      --brand-blue: #17AEF5;
      --brand-purple: #6E33F0;
      --brand-pink: #EC1C9B;
      --brand-grad: linear-gradient(135deg, #17AEF5 0%, #6E33F0 52%, #EC1C9B 100%);
      --gold: #6E33F0;
      --green: #17AEF5;
      --red: #e11d74;
      --shadow: 0 20px 46px rgba(63, 38, 128, .14);
      --shadow-card: 0 18px 44px rgba(63, 38, 128, .12), inset 0 1px 0 rgba(255,255,255,.6);
      --shadow-btn: 0 8px 20px rgba(110, 51, 240, .32), inset 0 1px 0 rgba(255,255,255,.4);
      --shadow-btn-hover: 0 14px 30px rgba(110, 51, 240, .46), inset 0 1px 0 rgba(255,255,255,.5);
      --glass-blur: saturate(1.35) blur(24px);
      --radius-card: 22px;
      --radius-ctrl: 13px;
      --radius-btn: 14px;
    }
    * { box-sizing: border-box; }
    html, body { min-height: 100%; }
    body {
      margin: 0;
      position: relative;
      min-height: 100vh;
      font: 14px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", sans-serif;
      background: var(--bg);
      color: var(--text);
      -webkit-font-smoothing: antialiased;
      overflow-x: hidden;
    }
    /* ── 极光背景光晕：三团模糊品牌色，缓慢流动/呼吸 ── */
    body::before, body::after {
      content: "";
      position: fixed;
      inset: -30vmax;
      z-index: -2;
      pointer-events: none;
    }
    body::before {
      background:
        radial-gradient(38vmax 34vmax at 14% 8%, rgba(23,174,245,.42), transparent 60%),
        radial-gradient(42vmax 38vmax at 88% 2%, rgba(236,28,155,.34), transparent 62%),
        radial-gradient(46vmax 40vmax at 76% 92%, rgba(110,51,240,.34), transparent 62%);
      filter: blur(60px);
      animation: aurora-drift 28s ease-in-out infinite alternate;
    }
    body::after {
      background:
        radial-gradient(34vmax 30vmax at 6% 82%, rgba(110,51,240,.28), transparent 60%),
        radial-gradient(38vmax 32vmax at 96% 60%, rgba(23,174,245,.30), transparent 62%);
      filter: blur(70px);
      animation: aurora-drift2 34s ease-in-out infinite alternate;
    }
    @keyframes aurora-drift {
      0%   { transform: translate3d(0,0,0) scale(1) rotate(0deg); }
      50%  { transform: translate3d(4vw,3vh,0) scale(1.12) rotate(4deg); }
      100% { transform: translate3d(-3vw,-2vh,0) scale(1.05) rotate(-3deg); }
    }
    @keyframes aurora-drift2 {
      0%   { transform: translate3d(0,0,0) scale(1.05); }
      50%  { transform: translate3d(-5vw,4vh,0) scale(1); }
      100% { transform: translate3d(3vw,-3vh,0) scale(1.14); }
    }
    @media (prefers-reduced-motion: reduce) {
      body::before, body::after { animation: none; }
    }
    header {
      min-height: 68px;
      height: auto;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 16px;
      padding: 10px 28px;
      background:
        linear-gradient(135deg, rgba(23,174,245,.18), rgba(110,51,240,.12) 52%, rgba(236,28,155,.16)),
        rgba(255,255,255,.55);
      color: var(--text);
      border-bottom: 1px solid var(--glass-line);
      box-shadow: 0 10px 30px rgba(63, 38, 128, .08);
      backdrop-filter: var(--glass-blur);
      -webkit-backdrop-filter: var(--glass-blur);
      position: sticky;
      top: 0;
      z-index: 50;
    }
    header::after {
      content: "";
      position: absolute;
      left: 0; right: 0; bottom: -1px;
      height: 3px;
      background: var(--brand-grad);
      box-shadow: 0 0 16px rgba(110,51,240,.5);
    }
    .brand {
      display: flex;
      flex: 0 0 auto;
      align-items: center;
      gap: 12px;
      font-size: 19px;
      font-weight: 800;
      letter-spacing: .2px;
      white-space: nowrap;
    }
    .brand > div:last-child {
      background: var(--brand-grad);
      -webkit-background-clip: text;
      background-clip: text;
      color: transparent;
    }
    /* [2026-07-20] 版本徽标：玻璃小胶囊，内容由 /api/status 的 appVersion 动态渲染 */
    .version-badge {
      font-size: 12px; font-weight: 700; letter-spacing: .3px;
      color: var(--muted);
      border: 1px solid var(--glass-line);
      background: rgba(255,255,255,.55);
      border-radius: 999px;
      padding: 2px 9px;
      align-self: center;
      /* 产品名渐变文字是 div:last-child 选择器，徽标是 span 不受影响 */
    }
    .mark {
      width: 38px; height: 38px; border-radius: 13px;
      display: grid; place-items: center;
      background: var(--brand-grad);
      color: #ffffff; font-weight: 900; font-size: 18px;
      box-shadow: 0 8px 20px rgba(110, 51, 240, .45), inset 0 1px 0 rgba(255,255,255,.55), inset 0 -2px 6px rgba(120,30,180,.3);
    }
    main {
      max-width: 1160px;
      margin: 18px auto 22px;
      padding: 0 20px 36px;
    }
    .tabs {
      max-width: 1160px;
      margin: 18px auto 0;
      padding: 0 20px;
      display: grid;
      grid-auto-flow: column;
      grid-auto-columns: max-content;
      gap: 8px;
    }
    .tab-btn {
      min-width: 108px;
      height: 40px;
      border: 1px solid var(--glass-line);
      border-radius: var(--radius-btn);
      background: rgba(255,255,255,.5);
      color: var(--muted);
      justify-content: center;
      font-weight: 700;
      backdrop-filter: var(--glass-blur);
      -webkit-backdrop-filter: var(--glass-blur);
      box-shadow: 0 6px 18px rgba(63,38,128,.06), inset 0 1px 0 rgba(255,255,255,.6);
      transition: transform .16s ease, box-shadow .16s ease, color .16s ease, border-color .16s ease, background .16s ease;
    }
    .tab-btn:hover {
      color: var(--brand-purple);
      border-color: rgba(110,51,240,.4);
      background: rgba(255,255,255,.72);
      transform: translateY(-1px);
    }
    .tab-btn.active {
      background: var(--brand-grad);
      border-color: transparent;
      color: white;
      box-shadow: var(--shadow-btn);
    }
    .tab-btn.active:hover { color: white; transform: translateY(-1px); box-shadow: var(--shadow-btn-hover); }
    .tab-panel { display: none; }
    .tab-panel.active { display: block; }
    #tabUpload.active {
      display: grid;
      grid-template-columns: 1fr 360px;
      gap: 18px;
    }
    section {
      background: var(--panel);
      border: 1px solid var(--glass-line);
      border-radius: var(--radius-card);
      box-shadow: var(--shadow-card);
      backdrop-filter: var(--glass-blur);
      -webkit-backdrop-filter: var(--glass-blur);
    }
    .panel { padding: 24px; }
    h2 {
      margin: 0 0 14px;
      font-size: 16px;
      font-weight: 800;
      position: relative;
      padding-bottom: 10px;
    }
    h2::after {
      content: "";
      position: absolute;
      left: 0; bottom: 0;
      width: 38px; height: 3px;
      border-radius: 999px;
      background: var(--brand-grad);
    }
    label { display: block; margin: 12px 0 6px; color: var(--muted); font-weight: 600; }
    input[type="text"], input[type="url"], input[type="file"], input[type="number"], select {
      width: 100%;
      border: 1px solid var(--glass-line);
      border-radius: var(--radius-ctrl);
      padding: 12px 13px;
      background: rgba(255,255,255,.55);
      color: var(--text);
      backdrop-filter: blur(8px);
      -webkit-backdrop-filter: blur(8px);
      box-shadow: inset 0 1px 2px rgba(63,38,128,.05);
      transition: border-color .15s ease, box-shadow .15s ease, background .15s ease;
    }
    input[type="text"]:focus, input[type="url"]:focus, input[type="number"]:focus, select:focus, textarea:focus {
      outline: none;
      border-color: rgba(110,51,240,.55);
      background: rgba(255,255,255,.85);
      box-shadow: 0 0 0 4px rgba(110, 51, 240, .14), inset 0 1px 2px rgba(63,38,128,.04);
    }
    textarea {
      width: 100%;
      min-height: 260px;
      border: 1px solid var(--glass-line);
      border-radius: var(--radius-ctrl);
      padding: 13px 14px;
      background: rgba(255,255,255,.55);
      color: var(--text);
      resize: vertical;
      backdrop-filter: blur(8px);
      -webkit-backdrop-filter: blur(8px);
      box-shadow: inset 0 1px 2px rgba(63,38,128,.05);
      font: 13px/1.55 Menlo, Consolas, "PingFang SC", monospace;
      transition: border-color .15s ease, box-shadow .15s ease, background .15s ease;
    }
    input[type="checkbox"] { margin-right: 8px; accent-color: var(--brand-purple); }
    .row { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; }
    button, .linkbtn {
      height: 38px;
      border: 1px solid var(--glass-line);
      border-radius: var(--radius-btn);
      background: rgba(255,255,255,.55);
      color: var(--text);
      padding: 0 16px;
      cursor: pointer;
      font-weight: 650;
      text-decoration: none;
      display: inline-flex;
      align-items: center;
      backdrop-filter: blur(10px);
      -webkit-backdrop-filter: blur(10px);
      box-shadow: 0 4px 12px rgba(63,38,128,.06), inset 0 1px 0 rgba(255,255,255,.6);
      transition: transform .14s ease, box-shadow .14s ease, border-color .14s ease, color .14s ease, background .14s ease;
    }
    button:not(.primary):not(.green):not(.red):not(.help-tip-trigger):hover,
    .linkbtn:hover {
      border-color: rgba(110,51,240,.45);
      color: var(--brand-purple);
      background: rgba(255,255,255,.78);
      transform: translateY(-1px);
      box-shadow: 0 8px 18px rgba(63, 38, 128, .14), inset 0 1px 0 rgba(255,255,255,.7);
    }
    button:not(.primary):not(.green):not(.red):not(.help-tip-trigger):active,
    .linkbtn:active { transform: translateY(0); box-shadow: none; }
    button.primary, button.green {
      background: var(--brand-grad);
      border-color: transparent;
      color: white;
      box-shadow: var(--shadow-btn), inset 0 1px 0 rgba(255,255,255,.35);
    }
    button.primary:hover, button.green:hover {
      transform: translateY(-1px);
      box-shadow: var(--shadow-btn-hover), inset 0 1px 0 rgba(255,255,255,.4);
    }
    button.primary:active, button.green:active {
      transform: translateY(0);
      box-shadow: 0 3px 8px rgba(110, 51, 240, .28), inset 0 1px 0 rgba(255,255,255,.3);
    }
    button.red {
      background: linear-gradient(135deg, #EC1C9B 0%, #e11d74 100%);
      border-color: transparent;
      color: white;
      box-shadow: 0 6px 14px rgba(225, 29, 116, .30), inset 0 1px 0 rgba(255,255,255,.32);
    }
    button.red:hover {
      transform: translateY(-1px);
      box-shadow: 0 11px 22px rgba(225, 29, 116, .40), inset 0 1px 0 rgba(255,255,255,.38);
    }
    button.red:active { transform: translateY(0); box-shadow: 0 3px 8px rgba(225, 29, 116, .28), inset 0 1px 0 rgba(255,255,255,.28); }
    button:disabled { opacity: .45; cursor: not-allowed; box-shadow: none; transform: none; }
    .status {
      display: inline-flex; align-items: center; gap: 8px;
      padding: 7px 14px; border-radius: 999px;
      background: rgba(255,255,255,.55); color: var(--text);
      border: 1px solid var(--glass-line);
      font-weight: 600;
      backdrop-filter: blur(12px);
      -webkit-backdrop-filter: blur(12px);
      box-shadow: 0 4px 14px rgba(63, 38, 128, .08), inset 0 1px 0 rgba(255,255,255,.6);
    }
    .header-actions {
      display: flex;
      flex: 1 1 auto;
      min-width: 0;
      align-items: center;
      justify-content: flex-end;
      gap: 10px;
      flex-wrap: nowrap;
    }
    .header-actions .status { min-width: 0; }
    .header-actions button { flex: 0 0 auto; }
    #loginText, #licenseText {
      display: block;
      min-width: 0;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    #loginText { max-width: 210px; }
    #licenseText { max-width: 250px; }
    .dot { width: 9px; height: 9px; border-radius: 50%; background: var(--brand-pink); box-shadow: 0 0 0 3px rgba(236,28,155,.18); }
    .dot.ok { background: var(--brand-blue); box-shadow: 0 0 0 3px rgba(23,174,245,.20); }
    .side-list { display: grid; gap: 10px; }
    .hint { color: var(--muted); font-size: 13px; margin-top: 8px; }
    .login-choices {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 10px;
      padding: 12px;
      margin-top: 10px;
      border: 1px solid var(--glass-line);
      border-radius: var(--radius-ctrl);
      background: rgba(255,255,255,.45);
    }
    .login-choices button { justify-content: center; white-space: nowrap; padding-left: 10px; padding-right: 10px; }
    .helper-state {
      display: flex;
      align-items: center;
      gap: 7px;
      min-height: 20px;
    }
    .helper-state .mini-dot { width: 7px; height: 7px; border-radius: 50%; background: #a8a4b5; }
    .helper-state.ok .mini-dot { background: var(--brand-blue); }
    .helper-state.warn .mini-dot { background: var(--brand-pink); }
    .wide { grid-column: 1 / -1; }
    .lyrics-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
    .history-toolbar {
      display: flex;
      flex-wrap: wrap;
      gap: 10px;
      align-items: center;
      justify-content: space-between;
      margin-bottom: 12px;
    }
    .history-table-wrap {
      max-height: 560px;
      overflow: auto;
      border: 1px solid var(--glass-line);
      border-radius: var(--radius-ctrl);
      background: rgba(255,255,255,.5);
      backdrop-filter: blur(10px);
      -webkit-backdrop-filter: blur(10px);
    }
    table {
      width: 100%;
      min-width: 1050px;
      table-layout: fixed;
      border-collapse: collapse;
      font-size: 13px;
    }
    th, td {
      border-bottom: 1px solid #eef0f6;
      padding: 11px 12px;
      text-align: left;
      vertical-align: top;
    }
    th {
      position: sticky;
      top: 0;
      z-index: 1;
      background: rgba(247,246,253,.9);
      backdrop-filter: blur(8px);
      -webkit-backdrop-filter: blur(8px);
      color: var(--muted);
      font-weight: 700;
    }
    tr.history-row { cursor: pointer; transition: background .12s ease; }
    tr.history-row:hover { background: rgba(110,51,240,.05); }
    tr.history-row.selected { background: rgba(110,51,240,.08); box-shadow: inset 3px 0 0 var(--brand-purple); }
    .status-pill {
      display: inline-flex;
      align-items: center;
      min-width: 58px;
      justify-content: center;
      padding: 3px 9px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 750;
      background: #eceef4;
      color: #374151;
    }
    .status-pill.success { background: rgba(23,174,245,.16); color: #0c6fa8; }
    .status-pill.failed { background: rgba(236,28,155,.15); color: #b01472; }
    .status-pill.running { background: rgba(110,51,240,.15); color: #5222c9; }
    .status-pill.stopped { background: #e6e8f2; color: #3d3d5c; }
    .mono { font-family: Menlo, Consolas, monospace; font-size: 12px; }
    .clip { max-width: 320px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .empty-state {
      padding: 28px;
      color: var(--muted);
      text-align: center;
    }
    pre {
      margin: 0;
      height: 420px;
      overflow: auto;
      background: linear-gradient(180deg, rgba(20,22,42,.92), rgba(28,20,58,.92));
      color: #e8e9f5;
      padding: 16px;
      border-radius: var(--radius-ctrl);
      font: 12px/1.55 Menlo, Consolas, monospace;
      white-space: pre-wrap;
      border: 1px solid rgba(110,51,240,.3);
      box-shadow: inset 0 1px 0 rgba(255,255,255,.06), 0 10px 26px rgba(63,38,128,.12);
    }
    .progress {
      height: 10px;
      background: rgba(120,110,180,.14);
      border-radius: 999px;
      overflow: hidden;
      margin: 16px 0;
      border: 1px solid rgba(255,255,255,.5);
      box-shadow: inset 0 1px 3px rgba(63,38,128,.12);
    }
    .bar {
      height: 100%; width: 0;
      background: var(--brand-grad);
      background-size: 200% 100%;
      border-radius: 999px;
      box-shadow: 0 0 14px rgba(110,51,240,.5), inset 0 1px 0 rgba(255,255,255,.4);
      transition: width .25s;
    }
    .progress-text {
      margin: -6px 0 12px;
      font-size: 13px;
      line-height: 1.5;
      color: var(--brand-purple);
      min-height: 20px;
    }
    .progress-text.done { color: var(--brand-blue); }
    .progress-text.failed { color: var(--brand-pink); }
    /* 客户报错卡：只展示稳定的人话结构，不展示内部上传日志或处理参数。 */
    .errbox {
      margin: 4px 0 12px;
      padding: 10px 12px;
      border: 1px solid var(--brand-pink);
      border-radius: 10px;
      background: rgba(255,80,120,.06);
      color: var(--brand-pink);
      font-size: 12px;
      line-height: 1.5;
      white-space: pre-wrap;
      word-break: break-word;
      max-height: 260px;
      overflow: auto;
    }
    .errbox-title { font-weight: 800; margin-bottom: 8px; font-size: 14px; }
    .customer-error-stage { color: var(--text); font-weight: 700; margin-bottom: 5px; }
    .customer-error-message { color: #9d155f; font-weight: 700; margin-bottom: 8px; }
    .customer-error-actions { margin: 6px 0 4px; padding-left: 20px; color: var(--text); }
    .customer-error-actions li { margin: 4px 0; }
    .customer-error-meta { margin-top: 8px; color: var(--muted); font-size: 11px; font-weight: 600; }
    .support-action { margin: 0 0 12px; }
    .rate-limit-card {
      margin: 12px 0;
      padding: 14px 16px;
      border: 1px solid #dfbc70;
      border-radius: 12px;
      background: #fff9ec;
      color: #654919;
      font-size: 13px;
      line-height: 1.65;
      overflow-wrap: anywhere;
    }
    .rate-limit-card h3 { margin: 0 0 6px; font-size: 15px; }
    .rate-limit-card p { margin: 5px 0; }
    .rate-limit-countdown { font-size: 17px; font-weight: 800; font-variant-numeric: tabular-nums; }
    .rate-limit-card.ready { border-color: #b9c6dd; background: #f5f8fd; color: #405573; }
    .rate-limit-card button { margin-top: 8px; }
    .hidden { display: none !important; }
    .faq-overlay {
      position: fixed; inset: 0; z-index: 10050;
      display: flex; align-items: center; justify-content: center;
      padding: 22px; background: rgba(24,20,48,.46);
      backdrop-filter: blur(10px); -webkit-backdrop-filter: blur(10px);
    }
    .faq-dialog {
      width: min(920px, 96vw); max-height: min(760px, 92vh); overflow: hidden;
      display: grid; grid-template-rows: auto 1fr auto;
      border: 1px solid rgba(255,255,255,.72); border-radius: 24px;
      background: rgba(250,249,255,.96); box-shadow: 0 28px 80px rgba(38,25,90,.28);
    }
    .faq-head { display:flex; align-items:flex-start; gap:14px; padding:22px 24px 16px; border-bottom:1px solid rgba(110,51,240,.12); }
    .faq-head-copy { flex:1; min-width:0; }
    .faq-head h2 { margin:0 0 4px; }
    .faq-head p { margin:0; color:var(--muted); }
    .faq-close { flex:0 0 auto; min-width:42px; padding:8px 12px; font-size:18px; }
    .faq-body { display:grid; grid-template-columns:minmax(190px, .8fr) minmax(0, 2fr); min-height:0; overflow:hidden; }
    .faq-topic-list { overflow:auto; padding:16px; border-right:1px solid rgba(110,51,240,.12); }
    .faq-topic-btn { width:100%; margin-bottom:8px; text-align:left; background:rgba(255,255,255,.72); }
    .faq-topic-btn.active { color:#fff; background:var(--brand-grad); }
    .faq-content { overflow:auto; padding:22px 26px 26px; }
    .faq-content h3 { margin:0 0 8px; font-size:20px; }
    .faq-summary { margin:0 0 18px; color:var(--muted); }
    .faq-steps { margin:0; padding-left:22px; color:var(--text); line-height:1.75; }
    .faq-actions { display:flex; flex-wrap:wrap; gap:10px; margin-top:20px; }
    .faq-foot { padding:13px 24px; color:var(--muted); border-top:1px solid rgba(110,51,240,.12); font-size:12px; }
    @media (max-width: 680px) {
      .faq-overlay { padding:10px; }
      .faq-body { grid-template-columns:1fr; grid-template-rows:auto 1fr; }
      .faq-topic-list { display:flex; gap:8px; overflow-x:auto; border-right:0; border-bottom:1px solid rgba(110,51,240,.12); }
      .faq-topic-btn { width:auto; white-space:nowrap; margin:0; }
    }
    /* ── 更新提示条 ── */
    .update-bar {
      display: flex; align-items: center; gap: 12px;
      padding: 11px 20px; margin: 0;
      background: linear-gradient(90deg, rgba(23,174,245,.2), rgba(110,51,240,.16), rgba(236,28,155,.16));
      border-bottom: 1px solid rgba(110,51,240,.22);
      backdrop-filter: var(--glass-blur);
      -webkit-backdrop-filter: var(--glass-blur);
      /* 跟随主题令牌：背景是半透明叠在深色页面上，写死浅色时代的深紫会看不见 */
      color: var(--text); font-size: 14px;
    }
    .update-bar #updateBarText { flex: 1; white-space: pre-line; overflow-wrap: anywhere; }
    .update-bar.recovery-warning { position: relative; z-index: 10000; background: #fff3d6; color: #603b00; border-color: #b77813; flex-wrap: wrap; }
    .update-bar button {
      border: none; cursor: pointer; border-radius: 8px;
      padding: 6px 14px; font-size: 13px; font-weight: 600;
      background: #6e33f0; color: #fff;
    }
    .update-bar button:hover { filter: brightness(1.08); }
    .update-bar .update-bar-close {
      background: transparent; color: var(--muted); font-size: 18px;
      padding: 2px 8px; font-weight: 400;
    }
    /* ── 更新窗口（#59 #60）：实色卡片 + 主题文字色，两种主题对比度都在 4.5:1 以上 ── */
    .update-dialog { position: fixed; inset: 0; z-index: 9000; display: flex; align-items: center;
      justify-content: center; padding: 24px; background: rgba(8,8,20,.48); }
    .update-dialog.hidden { display: none; }
    .update-dialog-card { width: min(520px, 100%); max-height: calc(100vh - 48px); overflow: auto;
      background: var(--panel-solid); color: var(--text); border: 1px solid var(--line);
      border-radius: var(--radius-card); box-shadow: var(--shadow); padding: 26px 28px 22px; }
    .update-dialog-card h2 { margin: 0 0 6px; font-size: 22px; line-height: 1.3; color: var(--text); }
    .update-dialog-versions { margin: 0 0 14px; color: var(--muted); font-size: 14px; }
    .update-dialog-notes { margin: 0 0 16px; padding-left: 20px; font-size: 15px; line-height: 1.65; color: var(--text); }
    .update-dialog-notes li { margin: 4px 0; }
    .update-dialog-progress { margin: 4px 0 14px; }
    .update-dialog-progress.hidden, .update-dialog-error.hidden, .update-dialog-actions .hidden { display: none; }
    .update-dialog-percent { font-size: 34px; font-weight: 700; line-height: 1.1; margin-bottom: 8px; color: var(--text); }
    .update-dialog-track { height: 10px; border-radius: 999px; background: var(--line); overflow: hidden; }
    .update-dialog-fill { height: 100%; width: 0; border-radius: 999px; background: var(--brand-grad); transition: width .4s ease; }
    .update-dialog-phase { margin: 10px 0 0; font-size: 14px; color: var(--text); white-space: pre-line; }
    .update-dialog-error { margin: 0 0 14px; font-size: 14px; color: var(--red); white-space: pre-line; }
    .update-dialog-actions { display: flex; justify-content: flex-end; gap: 10px; flex-wrap: wrap; }
    .update-dialog-actions button { border: 1px solid var(--line); cursor: pointer; border-radius: 10px;
      padding: 9px 18px; font-size: 14px; font-weight: 600; background: transparent; color: var(--text); }
    .update-dialog-actions button.primary { border-color: transparent; background: #6e33f0; color: #fff; }
    .update-dialog-actions button:disabled { opacity: .6; cursor: default; }
    /* ── 卡密激活遮罩 ── */
    #licenseOverlay {
      position: fixed;
      inset: 0;
      z-index: 9999;
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 24px;
      background:
        radial-gradient(1000px 640px at 8% -12%, rgba(23,174,245,.4), transparent 60%),
        radial-gradient(960px 620px at 104% -6%, rgba(236,28,155,.34), transparent 58%),
        radial-gradient(900px 620px at 60% 112%, rgba(110,51,240,.36), transparent 60%),
        rgba(28, 24, 54, .5);
      backdrop-filter: saturate(1.2) blur(16px);
      -webkit-backdrop-filter: saturate(1.2) blur(16px);
    }
    .lic-card {
      width: 100%;
      max-width: 440px;
      max-height: calc(100vh - 48px);
      overflow-y: auto;
      background: rgba(255,255,255,.7);
      border: 1px solid rgba(255,255,255,.75);
      border-radius: var(--radius-card);
      box-shadow: 0 40px 90px rgba(28, 16, 66, .42), inset 0 1px 0 rgba(255,255,255,.8);
      backdrop-filter: saturate(1.4) blur(30px);
      -webkit-backdrop-filter: saturate(1.4) blur(30px);
      padding: 32px 30px 30px;
    }
    .lic-brand { display: flex; align-items: center; gap: 12px; margin-bottom: 18px; }
    .lic-brand .mark { width: 40px; height: 40px; font-size: 20px; }
    .lic-brand .name { font-size: 18px; font-weight: 800; }
    .lic-brand .name > span {
      background: var(--brand-grad);
      -webkit-background-clip: text; background-clip: text; color: transparent;
    }
    .lic-title { margin: 0 0 4px; font-size: 20px; font-weight: 800; }
    .lic-sub { margin: 0 0 20px; color: var(--muted); font-size: 13px; }
    /* [2026-07-20] 激活/首屏版本号：同样只渲染后端下发的 appVersion */
    .lic-version { margin-left: auto; font-size: 12px; font-weight: 700; color: var(--muted); letter-spacing: .3px; }
    .lic-field-label { display: block; margin: 0 0 7px; color: var(--muted); font-weight: 700; font-size: 12px; letter-spacing: .3px; }
    .lic-machine {
      display: flex; align-items: center; gap: 8px;
      padding: 12px 13px; margin-bottom: 6px;
      background: rgba(255,255,255,.5);
      border: 1px solid var(--glass-line);
      border-radius: var(--radius-ctrl);
      box-shadow: inset 0 1px 2px rgba(63,38,128,.05);
    }
    .lic-machine code {
      flex: 1; min-width: 0;
      font: 14px/1.4 Menlo, Consolas, monospace;
      font-weight: 700;
      color: var(--brand-purple);
      white-space: nowrap;            /* 机器码始终横排一行，窄了横向滚，绝不竖排 */
      overflow-x: auto;
      letter-spacing: 1px;
      user-select: all;
    }
    .lic-copy {
      flex: none; height: 32px; padding: 0 12px;
      font-size: 12px; font-weight: 700;
    }
    .lic-copy.copied { color: var(--brand-blue); border-color: rgba(23,174,245,.5); }
    .lic-note { margin: 0 0 20px; color: var(--muted); font-size: 12px; line-height: 1.5; }
    .google-helper-tip {
      margin: 10px 0 0;
      padding: 10px 12px;
      border: 1px solid rgba(110,51,240,.18);
      border-radius: 10px;
      background: linear-gradient(135deg, rgba(23,174,245,.08), rgba(110,51,240,.07));
      color: #5d5875;
      font-size: 12px;
      line-height: 1.6;
      text-align: left;
    }
    .google-helper-tip strong { color: var(--text); }
    #licenseKeyInput {
      font: 14px/1.4 Menlo, Consolas, monospace;
      letter-spacing: .5px;
      text-transform: uppercase;
    }
    #licenseActivateBtn {
      width: 100%;
      height: 46px;
      margin-top: 16px;
      font-size: 15px;
      font-weight: 800;
      justify-content: center;
    }
    .lic-error {
      margin-top: 14px;
      padding: 10px 13px;
      border-radius: var(--radius-ctrl);
      background: rgba(236,28,155,.10);
      border: 1px solid rgba(236,28,155,.28);
      color: #b01472;
      font-size: 13px;
      font-weight: 600;
      word-break: break-all;
      white-space: normal;
    }
    .lic-status-chip { font-size: 12px; color: var(--muted); }
    .dropzone {
      margin-bottom: 14px;
      padding: 36px 20px;
      border: 1.5px dashed rgba(110,51,240,.3);
      border-radius: var(--radius-card);
      background: rgba(255,255,255,.35);
      backdrop-filter: blur(8px);
      -webkit-backdrop-filter: blur(8px);
      text-align: center;
      cursor: pointer;
      transition: border-color .18s, background .18s, box-shadow .18s, transform .18s;
    }
    .dropzone:hover, .dropzone:focus {
      border-color: rgba(110,51,240,.6);
      background: rgba(255,255,255,.55);
      transform: translateY(-1px);
      outline: none;
    }
    .dropzone.dragover {
      border-color: var(--brand-purple);
      background: rgba(110, 51, 240, .10);
      box-shadow: var(--shadow-btn), 0 0 0 4px rgba(110,51,240,.1);
    }
    .dropzone .dz-icon {
      width: 54px; height: 54px; margin: 0 auto 12px;
      display: flex; align-items: center; justify-content: center;
      font-size: 26px; color: #fff;
      border-radius: 999px;
      background: var(--brand-grad);
      box-shadow: 0 10px 24px rgba(110,51,240,.4), inset 0 1px 0 rgba(255,255,255,.5);
    }
    .dropzone .dz-title { font-size: 16px; font-weight: 600; color: var(--text); }
    .dropzone .dz-sub { margin-top: 6px; font-size: 13px; color: var(--muted); }
    .dropzone .dz-file {
      margin-top: 12px; padding: 8px 14px;
      display: inline-block; max-width: 100%;
      font-size: 14px; font-weight: 600;
      color: var(--brand-purple);
      background: rgba(110, 51, 240, .10);
      border-radius: 999px;
      word-break: break-all;
    }
    .upload-mode-group {
      margin: 14px 0 4px;
      padding: 0;
      border: 0;
    }
    .upload-mode-group legend {
      margin-bottom: 7px;
      color: var(--muted);
      font-size: 13px;
      font-weight: 700;
    }
    .upload-mode-grid {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 10px;
    }
    .upload-mode-option {
      position: relative;
      display: block;
      margin: 0;
      cursor: pointer;
    }
    .upload-mode-option input {
      position: absolute;
      width: 1px;
      height: 1px;
      opacity: 0;
      pointer-events: none;
    }
    .upload-mode-card {
      display: block;
      min-height: 92px;
      padding: 13px 14px;
      border: 1px solid var(--glass-line);
      border-radius: var(--radius-ctrl);
      background: rgba(255,255,255,.45);
      color: var(--text);
      box-shadow: inset 0 1px 0 rgba(255,255,255,.55);
      transition: border-color .15s ease, box-shadow .15s ease, background .15s ease, transform .15s ease;
    }
    .upload-mode-option:hover .upload-mode-card {
      transform: translateY(-1px);
      border-color: rgba(110,51,240,.38);
      background: rgba(255,255,255,.68);
    }
    .upload-mode-option input:focus + .upload-mode-card {
      box-shadow: 0 0 0 4px rgba(110,51,240,.12);
    }
    .upload-mode-option input:checked + .upload-mode-card {
      border-color: rgba(110,51,240,.62);
      background: linear-gradient(135deg, rgba(23,174,245,.10), rgba(236,28,155,.09));
      box-shadow: 0 0 0 2px rgba(110,51,240,.10), inset 0 1px 0 rgba(255,255,255,.7);
    }
    .upload-mode-option input:disabled + .upload-mode-card { opacity: .55; cursor: not-allowed; }
    .upload-mode-title {
      display: flex;
      align-items: center;
      gap: 7px;
      color: var(--text);
      font-size: 14px;
      font-weight: 800;
    }
    .upload-mode-badge {
      padding: 2px 7px;
      border-radius: 999px;
      color: #fff;
      background: var(--brand-grad);
      font-size: 10px;
      font-weight: 750;
    }
    .upload-mode-desc {
      display: block;
      margin-top: 6px;
      color: var(--muted);
      font-size: 12px;
      font-weight: 500;
      line-height: 1.55;
    }
    /* ── 2.6 暗黑全息视觉：只调整呈现层，不改变既有 DOM id 与业务事件 ── */
    :root {
      color-scheme: dark;
      --bg: #06060d;
      --panel: rgba(255,255,255,.045);
      --panel-solid: #11111f;
      --glass-line: rgba(255,255,255,.085);
      --line: rgba(255,255,255,.075);
      --text: #f3f4fc;
      --muted: rgba(240,242,255,.60);
      --faint: rgba(240,242,255,.38);
      --brand-blue: #2ad4ff;
      --brand-purple: #7a46ff;
      --brand-pink: #ff4fd1;
      --brand-grad: linear-gradient(115deg, #2ad4ff 0%, #7a46ff 52%, #ff4fd1 100%);
      --gold: #7a46ff;
      --green: #34e39b;
      --red: #ff5f8f;
      --shadow: 0 34px 90px rgba(0,0,0,.62), 0 8px 24px rgba(0,0,0,.4);
      --shadow-card: 0 20px 52px rgba(0,0,0,.5), inset 0 1px 0 rgba(255,255,255,.07);
      --shadow-btn: 0 10px 26px rgba(122,70,255,.42), inset 0 1px 0 rgba(255,255,255,.22);
      --shadow-btn-hover: 0 16px 38px rgba(122,70,255,.58), inset 0 1px 0 rgba(255,255,255,.3);
      --glass-blur: saturate(1.3) blur(28px);
      --radius-card: 20px;
      --radius-ctrl: 11px;
      --radius-btn: 11px;
      --mono: ui-monospace, "SF Mono", Menlo, monospace;
    }
    body {
      background:
        radial-gradient(70vmax 52vmax at 14% -6%, rgba(42,212,255,.10), transparent 60%),
        radial-gradient(64vmax 50vmax at 104% 8%, rgba(255,79,209,.085), transparent 60%),
        radial-gradient(78vmax 58vmax at 74% 114%, rgba(122,70,255,.11), transparent 62%),
        linear-gradient(160deg, #06060d 0%, #0a0a15 55%, #0f0f20 100%);
      color: var(--text);
    }
    /* 极细噪点：消除暗面色带，是暗色高级感的关键 */
    html::before {
      content: "";
      position: fixed;
      inset: 0;
      z-index: 0;
      pointer-events: none;
      opacity: .05;
      mix-blend-mode: overlay;
      background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='160' height='160'%3E%3Cfilter id='n'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='.85' numOctaves='2' stitchTiles='stitch'/%3E%3C/filter%3E%3Crect width='100%25' height='100%25' filter='url(%23n)'/%3E%3C/svg%3E");
    }
    body::before, body::after { opacity: .5; }
    header {
      min-height: 74px;
      padding: 10px 24px;
      background: rgba(255,255,255,.035);
      border-bottom-color: var(--glass-line);
      box-shadow: 0 12px 34px rgba(0,0,0,.45);
      backdrop-filter: blur(26px) saturate(135%);
      -webkit-backdrop-filter: blur(26px) saturate(135%);
    }
    header::after { height: 2px; opacity: .95; box-shadow: 0 0 18px rgba(122,70,255,.6); }
    .brand { font-size: 18px; letter-spacing: -.3px; }
    .mark {
      width: 40px; height: 40px;
      border-radius: 13px;
      box-shadow: 0 10px 26px rgba(122,70,255,.5), inset 0 1px rgba(255,255,255,.3);
    }
    .status {
      min-height: 34px;
      padding: 7px 12px;
      background: rgba(255,255,255,.05);
      border-color: var(--glass-line);
      color: var(--muted);
      box-shadow: none;
      font-size: 12px;
    }
    .tabs { margin-top: 14px; gap: 7px; }
    .tab-btn {
      height: 38px;
      min-width: 104px;
      background: rgba(255,255,255,.04);
      border-color: var(--line);
      color: var(--muted);
      box-shadow: none;
      transition: color .3s ease, border-color .3s ease, background .3s ease;
    }
    .tab-btn:hover { color: var(--text); border-color: var(--glass-line); }
    .tab-btn.active {
      color: #fff;
      border-color: transparent;
      background: var(--brand-grad);
      box-shadow: 0 0 22px rgba(122,70,255,.55);
    }
    main { margin-top: 12px; }
    section {
      background: var(--panel);
      border-color: var(--line);
      box-shadow: var(--shadow-card);
      backdrop-filter: blur(22px) saturate(125%);
      -webkit-backdrop-filter: blur(22px) saturate(125%);
    }
    .panel { padding: 23px; }
    h2 { font-size: 17px; letter-spacing: -.2px; color: var(--text); }
    .hint, small, label { color: var(--muted); }
    /* 数字、时长、百分比用等宽对齐 —— 专业工具的标配 */
    .clip, .progress-text, time, .mono { font-family: var(--mono); font-variant-numeric: tabular-nums; }
    input[type="text"], input[type="url"], input[type="file"], input[type="number"], select, textarea {
      background: rgba(255,255,255,.04);
      border-color: var(--glass-line);
      color: var(--text);
      box-shadow: inset 0 1px 2px rgba(0,0,0,.35);
      backdrop-filter: none;
      -webkit-backdrop-filter: none;
    }
    input::placeholder, textarea::placeholder { color: var(--faint); }
    input:focus, select:focus, textarea:focus {
      border-color: rgba(122,70,255,.6);
      box-shadow: 0 0 0 3px rgba(122,70,255,.18), inset 0 1px 2px rgba(0,0,0,.35);
      outline: none;
    }
    .dropzone {
      min-height: 194px;
      background: linear-gradient(145deg, rgba(42,212,255,.05), rgba(255,79,209,.04));
      border-color: rgba(122,70,255,.42);
      box-shadow: inset 0 1px rgba(255,255,255,.06);
      color: var(--muted);
    }
    .dropzone:hover, .dropzone:focus {
      border-color: var(--brand-purple);
      background: linear-gradient(145deg, rgba(42,212,255,.09), rgba(255,79,209,.07));
      box-shadow: 0 14px 34px rgba(122,70,255,.26);
    }
    .upload-mode-card { background: rgba(255,255,255,.04); border-color: var(--glass-line); }
    .upload-mode-option:hover .upload-mode-card { background: rgba(255,255,255,.07); }
    button, .linkbtn {
      min-height: 40px;
      height: auto;
      padding-top: 9px;
      padding-bottom: 9px;
      background: rgba(255,255,255,.05);
      border: 1px solid var(--glass-line);
      color: var(--text);
      box-shadow: inset 0 1px 0 rgba(255,255,255,.06);
      backdrop-filter: none;
      -webkit-backdrop-filter: none;
      transition: transform .25s ease, border-color .25s ease, background .25s ease, box-shadow .25s ease;
    }
    button:not(.primary):not(.green):not(.red):not(.help-tip-trigger):hover,
    .linkbtn:hover {
      border-color: rgba(122,70,255,.55);
      background: rgba(122,70,255,.14);
      color: #fff;
      box-shadow: 0 10px 24px rgba(0,0,0,.4);
      transform: translateY(-1px);
    }
    button.primary { box-shadow: var(--shadow-btn); }
    button.primary:hover { box-shadow: var(--shadow-btn-hover); transform: translateY(-1px); }
    button:disabled, .linkbtn:disabled { opacity: .45; transform: none; }
    .side-list > button { width: 100%; justify-content: center; }
    .google-helper-tip {
      border-color: rgba(42,212,255,.22);
      background: linear-gradient(135deg, rgba(42,212,255,.08), rgba(122,70,255,.07));
      color: var(--muted);
    }
    .helper-tools {
      margin-top: 10px;
      padding: 10px;
      border: 1px solid var(--line);
      border-radius: 13px;
      background: rgba(255,255,255,.035);
    }
    #tabDownload .download-links { display: grid; gap: 9px; margin: 14px 0; }
    #tabDownload .download-link-row { display: grid; grid-template-columns: 48px minmax(0, 1fr); align-items: center; gap: 10px; }
    #tabDownload .download-link-row label { margin: 0; color: var(--muted); font-size: 12px; }
    #tabDownload .download-link-row input { width: 100%; min-width: 0; box-sizing: border-box; }
    #tabDownload .download-destination { display: flex; align-items: center; gap: 18px; flex-wrap: wrap; margin-top: 18px; padding: 16px 18px; border: 1px solid rgba(122,70,255,.34); border-radius: 16px; background: rgba(122,70,255,.09); }
    #tabDownload .download-destination-info { flex: 1; min-width: 220px; }
    #tabDownload .download-destination .hint { margin: 5px 0 0; }
    #tabDownload #sunoDownloadChooseFolder { flex-shrink: 0; border: 1px solid rgba(122,70,255,.5); color: #cbb8ff; background: rgba(255,255,255,.05); font-weight: 700; box-shadow: none; }
    #tabDownload .folder-warning { color: var(--red); font-weight: 600; }
    #tabDownload .download-jobs { display: grid; gap: 10px; margin-top: 16px; }
    #tabDownload .download-job { border: 1px solid var(--line); border-radius: 13px; padding: 14px; background: rgba(255,255,255,.035); }
    #tabDownload .download-job[data-state="succeeded"] { border-color: rgba(52,227,155,.38); background: rgba(52,227,155,.08); }
    #tabDownload .download-job[data-state="failed"] { border-color: rgba(255,95,143,.38); background: rgba(255,95,143,.08); }
    #tabDownload .download-job-head { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
    #tabDownload .download-job-title { font-weight: 700; overflow-wrap: anywhere; min-width: 0; }
    #tabDownload .download-job-actions { display: flex; flex-wrap: wrap; justify-content: flex-end; gap: 7px; flex-shrink: 0; }
    #tabDownload .download-job-actions button { min-height: 34px; padding: 6px 10px; font-size: 12px; }
    #tabDownload .download-job .progress { margin-top: 12px; height: 6px; }
    #tabDownload .download-job .hint { margin: 7px 0 0; overflow-wrap: anywhere; }
    #tabDownload .download-job-message { margin: 9px 0 0; font-size: 13px; overflow-wrap: anywhere; }
    #tabDownload .download-job[data-state="failed"] .download-job-message { color: var(--red); }
    @media (max-width: 620px) {
      #tabDownload .download-job-head { align-items: flex-start; flex-direction: column; }
      #tabDownload .download-job-actions { justify-content: flex-start; }
    }
    #installHelperBtn {
      width: 100%;
      justify-content: center;
      border-color: rgba(42,212,255,.4);
      color: #8fe6ff;
      background: linear-gradient(135deg, rgba(42,212,255,.14), rgba(122,70,255,.12));
      box-shadow: 0 8px 22px rgba(0,0,0,.4);
      font-weight: 800;
    }
    #installHelperBtn:hover {
      color: #fff;
      border-color: transparent;
      background: linear-gradient(115deg, var(--brand-blue), var(--brand-purple));
      box-shadow: 0 14px 32px rgba(42,212,255,.4);
    }
    #cleanupLegacyHelperBtn, #continueHelperLoginBtn { width: 100%; margin-top: 8px; }
    .connect-guide {
      margin-top: 10px;
      padding: 10px 12px;
      border: 1px solid var(--line);
      border-radius: 13px;
      background: rgba(255,255,255,.035);
    }
    .connect-steps { list-style: none; margin: 0; padding: 0; display: grid; gap: 7px; }
    .connect-steps li {
      display: grid;
      grid-template-columns: 10px max-content minmax(0, 1fr);
      align-items: center;
      gap: 8px;
      font-size: 13px;
    }
    .connect-steps .step-label { font-weight: 700; }
    .connect-steps .step-text { color: var(--muted); overflow-wrap: anywhere; text-align: right; }
    .connect-steps .step-dot { width: 9px; height: 9px; border-radius: 50%; background: #a8a4b5; }
    .connect-steps li[data-state="done"] .step-dot { background: var(--brand-blue); box-shadow: 0 0 0 3px rgba(23,174,245,.20); }
    .connect-steps li[data-state="current"] .step-dot { background: var(--brand-purple); box-shadow: 0 0 0 3px rgba(110,51,240,.22); }
    .connect-steps li[data-state="warn"] .step-dot { background: var(--brand-pink); box-shadow: 0 0 0 3px rgba(236,28,155,.20); }
    .connect-steps li[data-state="current"] .step-text,
    .connect-steps li[data-state="warn"] .step-text { color: var(--text); font-weight: 700; }
    .connect-next { margin: 10px 0 0; font-size: 13px; line-height: 1.55; white-space: pre-wrap; overflow-wrap: anywhere; }
    #getChromeBtn { width: 100%; margin-top: 8px; }
    .guide-active #helperState,
    .guide-active #helperGuide[data-kind="migration"] { display: none; }
    button.next-step-target {
      outline: 2px solid var(--brand-purple);
      outline-offset: 2px;
    }
    #helperGuide { margin: 9px 2px 0; }
    #loginGuide, #helperGuide, #helperStateText {
      white-space: pre-wrap;
      overflow-wrap: anywhere;
      word-break: break-word;
    }
    #cleanupScanBtn {
      border-color: rgba(122,70,255,.45);
      color: #cbb8ff;
      background: linear-gradient(135deg, rgba(42,212,255,.1), rgba(122,70,255,.14));
      box-shadow: 0 8px 22px rgba(0,0,0,.4);
      font-weight: 800;
    }
    #cleanupScanBtn:hover {
      color: #fff;
      border-color: transparent;
      background: linear-gradient(115deg, var(--brand-blue), var(--brand-purple));
      box-shadow: 0 14px 32px rgba(122,70,255,.45);
    }
    #cleanupDeleteBtn { font-weight: 800; }
    .cleanup-result { margin-top: 14px; padding: 16px 18px; border: 1px solid var(--glass-line);
      border-radius: 14px; background: rgba(255,255,255,.045); color: var(--text); font-size: 16px;
      font-weight: 650; line-height: 1.7; white-space: pre-line; }
    .cleanup-result.success { border-color: rgba(52,227,155,.4); background: rgba(52,227,155,.1); color: #9af2cd; }
    .cleanup-result.warning { border-color: rgba(255,196,94,.4); background: rgba(255,196,94,.1); color: #ffd79a; }
    .cleanup-result.working { border-color: rgba(122,70,255,.4); background: rgba(122,70,255,.12); color: #cbb8ff; }
    .history-table-wrap { background: rgba(255,255,255,.035); border-color: var(--line); }
    th { background: rgba(255,255,255,.05); color: var(--muted); }
    td { border-color: var(--line); }
    #licenseOverlay { background: rgba(4,4,10,.78); backdrop-filter: blur(10px); -webkit-backdrop-filter: blur(10px); }
    .lic-card {
      background: linear-gradient(165deg, rgba(255,255,255,.07), rgba(255,255,255,.03));
      border-color: var(--glass-line);
      box-shadow: 0 36px 90px rgba(0,0,0,.7), inset 0 1px 0 rgba(255,255,255,.1);
    }
    @media (prefers-reduced-motion: reduce) {
      body::before, body::after { animation: none; }
      button, .linkbtn, .tab-btn { transition: none; }
    }
    @media (max-width: 880px) {
      #tabUpload.active { grid-template-columns: 1fr; }
      header {
        align-items: flex-start;
        flex-wrap: wrap;
        padding: 10px 16px;
      }
      .header-actions {
        flex: 1 1 100%;
        justify-content: flex-start;
        flex-wrap: wrap;
      }
      #loginText { max-width: min(420px, calc(100vw - 82px)); }
      #licenseText { max-width: min(300px, calc(100vw - 82px)); }
      .lyrics-grid { grid-template-columns: 1fr; }
      .tabs { overflow-x: auto; }
      .clip { max-width: 180px; }
      .upload-mode-grid { grid-template-columns: 1fr; }
    }
    /* 基础样式里写死的亮色残留，在暗色下补齐 */
    .status-pill { background: rgba(255,255,255,.07); color: var(--muted); }
    .status-pill.stopped { background: rgba(255,255,255,.07); color: var(--faint); }
    .status-pill.failed { background: rgba(255,79,209,.18); color: #ff9ed8; }
    .status-pill.running { background: rgba(122,70,255,.2); color: #cbb8ff; }
    .rate-limit-card {
      border-color: rgba(255,196,94,.38);
      background: rgba(255,196,94,.1);
      color: #ffd79a;
    }
    .rate-limit-card.ready {
      border-color: rgba(42,212,255,.35);
      background: rgba(42,212,255,.09);
      color: #9fe4ff;
    }
    .faq-overlay { background: rgba(4,4,10,.78); }
    .empty-state { color: var(--faint); }
    /* 统一输入对比度：焦点、系统自动填充也必须使用同一套前景/背景。 */
    :root { color-scheme: dark; --field-bg: #171925; --field-focus: #202239; --field-text: #f1f2fa; --field-placeholder: #a6adc4; }
    input[type="text"], input[type="url"], input[type="search"], input[type="password"], input[type="email"], input[type="number"], select, textarea {
      background: var(--field-bg); color: var(--field-text); caret-color: #8fdeff;
      -webkit-text-fill-color: var(--field-text); border-color: #4d526e;
    }
    input[type="search"] { min-width: 180px; padding: 12px 13px; border: 1px solid #4d526e; border-radius: var(--radius-ctrl); }
    input[type="text"]:focus, input[type="url"]:focus, input[type="search"]:focus, input[type="password"]:focus, input[type="email"]:focus, input[type="number"]:focus, select:focus, textarea:focus {
      background: var(--field-focus); color: var(--field-text); -webkit-text-fill-color: var(--field-text);
      border-color: #a88cff; box-shadow: 0 0 0 3px rgba(168,140,255,.22);
    }
    input::placeholder, textarea::placeholder { color: var(--field-placeholder); -webkit-text-fill-color: var(--field-placeholder); opacity: 1; }
    input:-webkit-autofill, input:-webkit-autofill:focus {
      -webkit-box-shadow: 0 0 0 1000px var(--field-bg) inset; -webkit-text-fill-color: var(--field-text); caret-color: #8fdeff;
    }
    input::selection, textarea::selection { background: #6745b5; color: #fff; -webkit-text-fill-color: #fff; }
    select option { background: var(--field-bg); color: var(--field-text); }
    input:disabled, textarea:disabled, select:disabled { opacity: .65; cursor: not-allowed; }
    .tabs { display: flex; flex-wrap: wrap; }
    .tab-btn { color: #d6d9ed; border-color: #55577f; background: #24273e; }
    .tab-btn[data-tab="tabLyrics"] { border-color: #477864; }
    .tab-btn[data-tab="tabDownload"] { border-color: #407996; }
    .tab-btn[data-tab="tabStems"] { border-color: #8560a8; }
    .tab-btn[data-tab="tabCleanup"] { border-color: #8c713c; }
    .tab-btn[data-tab="tabSupport"] { border-color: #586c91; }
    .tabs .tab-btn.active, .tabs .tab-btn.active:hover { color: #fff; border-color: transparent; background: var(--brand-grad); }
    button:not(.primary):not(.green):not(.red):not(.tab-btn):not(.help-tip-trigger):enabled { background: #273653; color: #e4edff; border-color: #5476a9; }
    button:enabled:focus-visible, summary:focus-visible { outline: 3px solid #a88cff; outline-offset: 3px; }
    button:disabled { background: #252634; color: #858a9d; border-color: #454654; box-shadow: none; cursor: not-allowed; opacity: .75; }
    .rate-limit-card h3 { font-size: 20px; }
    .rate-limit-instruction { padding: 13px 15px; border-radius: 10px; background: #f8cf7b; color: #382400; font-size: 19px; line-height: 1.65; font-weight: 800; }
    .cleanup-sections { display: grid; grid-template-columns: minmax(230px, .7fr) minmax(0, 1.3fr); gap: 20px; }
    .cleanup-section { padding: 18px; border: 1px solid var(--glass-line); border-radius: 16px; background: rgba(255,255,255,.025); }
    .cleanup-section h3 { margin-top: 0; }
    #tabSupport .side-list { display: flex; flex-wrap: wrap; gap: 10px; }
    #tabSupport .side-list button { width: auto; }
    .suno-library { border: 1px solid #465378; background: rgba(42,120,210,.06); border-radius: 16px; padding: 18px; }
    #sunoLibrarySearch { flex: 1; }
    .library-batch-toolbar { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; padding: 14px; margin-top: 14px; border: 1px solid #566487; border-radius: 12px; background: #1e2941; }
    .library-batch-group { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
    .library-batch-actions { padding-left: 12px; border-left: 1px solid #566487; }
    #sunoLibrarySelection { flex-basis: 100%; margin: 0; color: #d7e6ff; font-weight: 650; }
    #sunoLibraryBatchStatus { margin: 12px 0 0; padding: 12px 14px; border: 1px solid #6b80bb; border-radius: 10px; background: #243453; color: #eef4ff; line-height: 1.7; white-space: pre-line; overflow-wrap: anywhere; }
    .library-filter-notice { display: flex; align-items: center; flex-wrap: wrap; gap: 12px; margin: 12px 0; padding: 14px 16px; border: 2px solid #edb95e; border-radius: 12px; background: #3a2c16; color: #fff0cf; }
    .library-filter-notice p { flex: 1; min-width: 200px; margin: 0; font-size: 15px; font-weight: 650; line-height: 1.6; overflow-wrap: anywhere; }
    .library-filter-notice button { flex: 0 0 auto; background: #ffcf7a; color: #2a1a04; border-color: #ffcf7a; font-weight: 700; }
    .suno-library-songs { display: grid; gap: 8px; max-height: 420px; overflow: auto; margin: 12px 0; }
    .library-song { display: flex; align-items: center; gap: 12px; margin: 0; padding: 11px; border: 1px solid #414964; border-radius: 12px; cursor: pointer; }
    .library-song:has(input:checked) { background: #293653; border-color: #779de2; }
    .library-song-check { flex: 0 0 auto; width: 18px; height: 18px; }
    .library-song-cover { width: 42px; height: 42px; border-radius: 8px; object-fit: cover; }
    .library-song-text { min-width: 0; flex: 1; }
    .library-song-download { flex: 0 0 auto; min-width: 72px; padding: 9px 15px; margin-left: auto; }
    .library-song-delete { flex: 0 0 auto; min-width: 64px; padding: 9px 12px; }
    .library-song-title { display: block; color: var(--text); overflow-wrap: anywhere; }
    .library-song-detail { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; color: var(--muted); font-size: 12px; margin-top: 4px; }
    .library-song-state { color: #ffd17b; }
    .help-tip { display: inline-flex; align-items: center; vertical-align: middle; margin-left: 4px; }
    .help-tip > button.help-tip-trigger, #tabStems .help-tip > button.help-tip-trigger { position: relative; display: inline-flex; align-items: center; justify-content: center; width: 24px; height: 24px; min-width: 24px; min-height: 24px; padding: 0; margin: 0; border: 0; border-radius: 50%; background: transparent; color: var(--muted); font: 600 11px/1 Georgia,serif; cursor: help; box-shadow: none; }
    .help-tip-trigger::before { content: ""; position: absolute; width: 16px; height: 16px; box-sizing: border-box; border: 1px solid currentColor; border-radius: 50%; pointer-events: none; }
    .help-tip > button.help-tip-trigger:hover, .help-tip > button.help-tip-trigger[aria-expanded="true"], #tabStems .help-tip > button.help-tip-trigger:hover, #tabStems .help-tip > button.help-tip-trigger[aria-expanded="true"] { background: rgba(127,127,127,.10); color: var(--text); }
    .help-tip > button.help-tip-trigger:focus-visible, #tabStems .help-tip > button.help-tip-trigger:focus-visible { outline: 2px solid var(--brand-blue); outline-offset: 2px; }
    .help-tip-content { display: none !important; }
    .help-tip-popup { position: fixed; z-index: 40000; box-sizing: border-box; width: max-content; max-width: min(360px,calc(100vw - 24px)); max-height: calc(100vh - 24px); overflow: auto; margin: 0; padding: 12px 15px; border: 1px solid #7e8eb0; border-radius: 10px; background: #19243b; color: #f0f4ff; box-shadow: 0 8px 32px #0008; font: 400 14px/1.65 system-ui,sans-serif; white-space: pre-line; overflow-wrap: anywhere; }
    .help-tip-popup[hidden] { display: none; }
    #sunoDownloadFolderHint:not(.folder-warning), #loginGuide:empty { display: none; }
    .download-link-alternative { margin: 18px 0; padding: 14px 16px; border: 1px solid var(--glass-line); border-radius: 12px; }
    summary { cursor: pointer; color: #c8cfff; }
    @media (max-width: 760px) { .cleanup-sections { grid-template-columns: 1fr; } .tab-btn { min-width: 95px; flex: 1 0 auto; } .library-batch-actions { padding: 10px 0 0; border-left: 0; border-top: 1px solid #566487; width: 100%; } .library-song { flex-wrap: wrap; } .library-song-text { flex-basis: calc(100% - 90px); } }

    /* ══ 3.0 界面：按官网首屏概念窗口改版 ══
       只改呈现层：左侧竖排编号导航、深色窗口质感、上传页状态区。
       不改任何 DOM id、按钮文字或业务事件；不使用 color-mix（兼容 macOS 12 的 WebKit）。 */
    :root {
      --bg: #0b0c11;
      --panel: rgba(255,255,255,.035);
      --panel-solid: #15161e;
      --glass-line: rgba(255,255,255,.10);
      --line: rgba(255,255,255,.08);
      --text: #f9f9fd;
      --muted: rgba(255,255,255,.68);
      --faint: rgba(255,255,255,.50);
      --brand-grad: linear-gradient(145deg, #2f8bff 0%, #7655ff 52%, #e31591 100%);
      --field-bg: #14151d;
      --field-focus: #1a1b26;
      --fl-accent: #a94dff;
      --fl-accent-rgb: 169,77,255;
      --fl-header-h: 58px;
      --fl-nav-w: 104px;
    }
    html[data-fl-tab="tabUpload"] { --fl-accent: #a94dff; --fl-accent-rgb: 169,77,255; }
    html[data-fl-tab="tabLyrics"] { --fl-accent: #e8609f; --fl-accent-rgb: 232,96,159; }
    html[data-fl-tab="tabDownload"] { --fl-accent: #46a7ff; --fl-accent-rgb: 70,167,255; }
    html[data-fl-tab="tabStems"] { --fl-accent: #ff7d5e; --fl-accent-rgb: 255,125,94; }
    html[data-fl-tab="tabCleanup"] { --fl-accent: #f2a93b; --fl-accent-rgb: 242,169,59; }
    html[data-fl-tab="tabHistory"] { --fl-accent: #4dd8ae; --fl-accent-rgb: 77,216,174; }
    html[data-fl-tab="tabSupport"] { --fl-accent: #bcd35a; --fl-accent-rgb: 188,211,90; }
    html::before { opacity: .035; }
    body {
      display: grid;
      grid-template-columns: var(--fl-nav-w) minmax(0, 1fr);
      grid-template-rows: auto auto minmax(0, 1fr);
      grid-template-areas: "hd hd" "nav upd" "nav main";
      min-height: 100vh;
      background:
        radial-gradient(52vmax 40vmax at 84% -8%, rgba(var(--fl-accent-rgb), .13), transparent 62%),
        radial-gradient(40vmax 34vmax at -6% 104%, rgba(118,85,255,.08), transparent 64%),
        linear-gradient(145deg, #181922 0%, #0b0c11 72%);
      background-attachment: fixed;
      transition: background .5s ease;
    }
    body::before, body::after { display: none; }
    header {
      grid-area: hd;
      min-height: var(--fl-header-h);
      padding: 8px 20px;
      background: rgba(17,18,25,.82);
      border-bottom: 1px solid var(--line);
      box-shadow: none;
      backdrop-filter: blur(18px) saturate(130%);
      -webkit-backdrop-filter: blur(18px) saturate(130%);
    }
    header::after { display: none; }
    .brand { gap: 10px; font-size: 15px; font-weight: 720; letter-spacing: -.01em; }
    .brand > div:last-child { background: none; -webkit-background-clip: border-box; background-clip: border-box; color: var(--text); }
    .mark {
      width: 30px; height: 30px; border-radius: 9px; font-size: 14px;
      background: var(--brand-grad);
      box-shadow: 0 8px 18px rgba(114,82,245,.34);
    }
    .version-badge { border: 0; background: transparent; padding: 0; color: rgba(255,255,255,.45); font: 500 12px/1 var(--mono); letter-spacing: 0; }
    .status {
      min-height: 30px; padding: 5px 11px;
      background: rgba(255,255,255,.04);
      border-color: var(--line);
      color: rgba(255,255,255,.78);
      font-size: 12px;
    }
    .dot { width: 7px; height: 7px; background: #ef3ca6; box-shadow: 0 0 9px rgba(239,60,166,.8); }
    .dot.ok { background: #4dd8ae; box-shadow: 0 0 9px rgba(77,216,174,.8); }
    header .header-actions button { min-height: 32px; padding: 5px 12px; font-size: 12px; }
    #updateBar { grid-area: upd; }
    .update-bar { background: rgba(var(--fl-accent-rgb), .12); border-bottom-color: rgba(var(--fl-accent-rgb), .3); }
    .update-bar button { background: var(--fl-accent); }

    /* 左侧竖排导航：编号由 CSS 计数生成，分轨不可用时整项被移除，编号自动顺延 */
    nav.tabs {
      grid-area: nav;
      position: sticky;
      top: var(--fl-header-h);
      align-self: start;
      height: calc(100vh - var(--fl-header-h));
      max-width: none;
      margin: 0;
      padding: 14px 10px;
      display: flex;
      flex-direction: column;
      flex-wrap: nowrap;
      gap: 6px;
      overflow-y: auto;
      border-right: 1px solid rgba(255,255,255,.07);
      background: rgba(255,255,255,.018);
      counter-reset: fltab;
    }
    .tabs .tab-btn, .tabs .tab-btn[data-tab] {
      counter-increment: fltab;
      flex: 0 0 auto;
      width: 100%;
      min-width: 0;
      min-height: 62px;
      height: auto;
      padding: 8px 4px;
      flex-direction: column;
      justify-content: center;
      align-items: center;
      gap: 4px;
      border: 1px solid transparent;
      border-radius: 11px;
      background: transparent;
      color: rgba(255,255,255,.66);
      font-size: 13px;
      font-weight: 650;
      line-height: 1.25;
      text-align: center;
      white-space: normal;
      box-shadow: none;
      transform: none;
      transition: color .18s ease, background .18s ease, border-color .18s ease;
    }
    .tabs .tab-btn::before {
      content: counter(fltab, decimal-leading-zero);
      font: 600 11px/1 var(--mono);
      letter-spacing: .02em;
      color: var(--fl-num, rgba(255,255,255,.6));
      opacity: .92;
      transition: color .18s ease, text-shadow .18s ease, opacity .18s ease;
    }
    .tabs .tab-btn[data-tab="tabLogin"] { --fl-num: #6fc4de; --fl-tab: #38c8f0; }
    .tabs .tab-btn[data-tab="tabUpload"] { --fl-num: #ad8cf0; --fl-tab: #a94dff; }
    .tabs .tab-btn[data-tab="tabLyrics"] { --fl-num: #dc8fb4; --fl-tab: #e8609f; }
    .tabs .tab-btn[data-tab="tabDownload"] { --fl-num: #7aaee8; --fl-tab: #46a7ff; }
    .tabs .tab-btn[data-tab="tabStems"] { --fl-num: #e59a85; --fl-tab: #ff7d5e; }
    .tabs .tab-btn[data-tab="tabCleanup"] { --fl-num: #d9b16f; --fl-tab: #f2a93b; }
    .tabs .tab-btn[data-tab="tabHistory"] { --fl-num: #79cbb0; --fl-tab: #4dd8ae; }
    .tabs .tab-btn[data-tab="tabSupport"] { --fl-num: #b5c07e; --fl-tab: #bcd35a; }
    .tabs .tab-btn[data-tab]:hover { color: #fff; background: rgba(255,255,255,.055); border-color: transparent; transform: none; }
    .tabs .tab-btn[data-tab]:hover::before { color: var(--fl-tab, #fff); opacity: 1; text-shadow: 0 0 10px var(--fl-tab, transparent); }
    .tabs .tab-btn.active[data-tab], .tabs .tab-btn.active[data-tab]:hover {
      color: #fff;
      border-color: rgba(var(--fl-accent-rgb), .48);
      background: rgba(var(--fl-accent-rgb), .16);
      box-shadow: inset 0 0 22px rgba(var(--fl-accent-rgb), .12);
    }
    .tabs .tab-btn.active::before { opacity: 1; color: var(--fl-tab, var(--fl-accent)); text-shadow: 0 0 10px rgba(var(--fl-accent-rgb), .55); }
    .tabs .tab-btn[data-tab]:focus-visible { outline: 2px solid var(--fl-accent); outline-offset: 2px; }
    .tab-btn[data-tab="tabStems"][data-stem-state]::after { margin: 2px 0 0; font-size: 10px; line-height: 15px; padding: 0 6px; }
    main { grid-area: main; width: 100%; max-width: 1200px; margin: 0 auto; padding: 20px 24px 40px; }

    /* 卡片、标题、按钮、输入框：向概念窗口的低饱和深色靠拢 */
    section {
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius: 18px;
      box-shadow: inset 0 1px 0 rgba(255,255,255,.04);
      backdrop-filter: none;
      -webkit-backdrop-filter: none;
    }
    .panel { padding: 22px 24px; }
    h2 { font-size: 16px; font-weight: 720; letter-spacing: -.01em; padding-bottom: 9px; }
    h2::after { width: 26px; height: 2px; background: var(--fl-accent); box-shadow: 0 0 10px rgba(var(--fl-accent-rgb), .7); }
    button, .linkbtn { border-radius: 10px; }
    button:not(.primary):not(.green):not(.red):not(.tab-btn):not(.help-tip-trigger):enabled {
      background: rgba(255,255,255,.05);
      color: #eceef8;
      border-color: rgba(255,255,255,.15);
    }
    button:not(.primary):not(.green):not(.red):not(.tab-btn):not(.help-tip-trigger):enabled:hover {
      color: #fff;
      border-color: rgba(var(--fl-accent-rgb), .5);
      background: rgba(var(--fl-accent-rgb), .13);
      box-shadow: none;
    }
    button.primary, button.green {
      background: var(--brand-grad);
      color: #fff;
      box-shadow: 0 8px 22px rgba(118,85,255,.32), inset 0 1px 0 rgba(255,255,255,.22);
    }
    button.primary:hover, button.green:hover { box-shadow: 0 12px 30px rgba(118,85,255,.46), inset 0 1px 0 rgba(255,255,255,.28); }
    button:disabled, button.primary:disabled, button.green:disabled, button.red:disabled { background: rgba(255,255,255,.035); color: rgba(255,255,255,.42); border-color: rgba(255,255,255,.08); box-shadow: none; }
    .progress { border: 0; background: rgba(255,255,255,.08); box-shadow: none; }
    .bar { background: linear-gradient(90deg, rgba(var(--fl-accent-rgb), .65), var(--fl-accent)); box-shadow: 0 0 12px rgba(var(--fl-accent-rgb), .55); }
    .progress-text { color: var(--fl-accent); }
    /* 3.0.1：助手区被提到登录按钮下面时，和上面的按钮拉开一点 */
    #helperDetails.helper-tools-promoted { margin-top: 12px; margin-bottom: 4px; }
    /* 登录卡里助手区的按钮全部收起时，不留一个空框 */
    #helperDetails:not(:has(> :not(.hidden):not([hidden]))) { display: none; }
    input[type="text"], input[type="url"], input[type="search"], input[type="password"], input[type="email"], input[type="number"], select, textarea {
      border-color: rgba(255,255,255,.14);
      border-radius: 10px;
    }
    input[type="text"]:focus, input[type="url"]:focus, input[type="search"]:focus, input[type="password"]:focus, input[type="email"]:focus, input[type="number"]:focus, select:focus, textarea:focus {
      border-color: rgba(var(--fl-accent-rgb), .7);
      box-shadow: 0 0 0 3px rgba(var(--fl-accent-rgb), .2);
    }
    .history-table-wrap, .suno-library, .cleanup-section, .connect-guide, .helper-tools, .download-link-alternative {
      border-color: var(--line);
      background: rgba(255,255,255,.025);
    }
    .library-batch-toolbar { background: rgba(255,255,255,.035); border-color: var(--line); }
    .library-batch-actions { border-left-color: var(--line); }
    .library-song { border-color: rgba(255,255,255,.09); }
    .library-song:has(input:checked) { background: rgba(var(--fl-accent-rgb), .12); border-color: rgba(var(--fl-accent-rgb), .5); }
    #sunoLibraryBatchStatus { background: rgba(255,255,255,.04); border-color: rgba(var(--fl-accent-rgb), .4); }
    #tabDownload .download-destination { border-color: rgba(var(--fl-accent-rgb), .34); background: rgba(var(--fl-accent-rgb), .07); }
    th { background: #15161e; }
    .lic-card { background: linear-gradient(145deg, #181922, #0e0f15 72%); border-color: rgba(255,255,255,.12); }
    .faq-dialog, .update-dialog-card { background: #15161e; border-color: rgba(255,255,255,.12); }
    .faq-topic-btn.active { background: rgba(var(--fl-accent-rgb), .2); border-color: rgba(var(--fl-accent-rgb), .5); }
    #tabStems button:enabled:not(#stemStart):not(.primary):not([aria-pressed=true]) { background: rgba(255,255,255,.05); border-color: rgba(255,255,255,.15); color: #eceef8; }
    #tabStems button:enabled:not(#stemStart):not(.primary):not([aria-pressed=true]):hover { background: rgba(var(--fl-accent-rgb), .13); border-color: rgba(var(--fl-accent-rgb), .5); color: #fff; }
    #tabStems .stem-job-form, #tabStems .stem-track { border-color: var(--line); background: rgba(255,255,255,.03); }
    #tabStems .stem-progress { border-color: rgba(var(--fl-accent-rgb), .35); background: rgba(var(--fl-accent-rgb), .07); }

    /* 上传页只放上传；Suno 登录单独一页（左侧导航第一个） */
    #tabUpload.active { grid-template-columns: minmax(0, 1fr); gap: 18px; align-items: start; }
    #tabLogin.active { display: block; }
    html[data-fl-login="ok"] #tabLogin { --fl-accent: #4dd8ae; --fl-accent-rgb: 77,216,174; }
    html[data-fl-login="pending"] #tabLogin { --fl-accent: #f2a93b; --fl-accent-rgb: 242,169,59; }
    html[data-fl-login="off"] #tabLogin { --fl-accent: #ef3ca6; --fl-accent-rgb: 239,60,166; }
    .fl-login-card {
      position: relative;
      max-width: 600px;
      margin: 28px auto 0;
      overflow: hidden;
      border: 1px solid rgba(255,255,255,.09);
      border-radius: 22px;
      background:
        radial-gradient(360px 220px at 50% -40px, rgba(var(--fl-accent-rgb), .2), transparent 72%),
        linear-gradient(180deg, rgba(255,255,255,.035), rgba(255,255,255,.012));
      box-shadow: 0 30px 80px rgba(0,0,0,.45), inset 0 1px 0 rgba(255,255,255,.05);
      transition: background .4s ease;
    }
    .fl-login-card::before {
      content: ""; position: absolute; top: 0; left: 18%; right: 18%; height: 1px;
      background: linear-gradient(90deg, transparent, rgba(var(--fl-accent-rgb), .9), transparent);
    }
    #tabLogin .fl-login { margin: 0; padding: 20px 34px 28px; text-align: center; border: 0; border-radius: 0; background: transparent; box-shadow: none; }
    .fl-login-top {
      display: flex; align-items: center; justify-content: space-between;
      color: rgba(255,255,255,.55); font: 500 12px/1.4 var(--mono); letter-spacing: .1em; text-transform: uppercase;
    }
    .fl-login-orb {
      position: relative; width: 84px; height: 84px; margin: 22px auto 18px; border-radius: 50%;
      display: grid; place-items: center; color: var(--fl-accent);
      border: 1px solid rgba(var(--fl-accent-rgb), .5);
      background: radial-gradient(circle at 50% 30%, rgba(var(--fl-accent-rgb), .3), rgba(var(--fl-accent-rgb), .06) 72%);
      box-shadow: 0 0 0 8px rgba(var(--fl-accent-rgb), .06), 0 0 46px rgba(var(--fl-accent-rgb), .3);
      transition: color .4s ease, border-color .4s ease, box-shadow .4s ease;
    }
    .fl-login-orb svg { width: 38px; height: 38px; filter: drop-shadow(0 0 8px rgba(var(--fl-accent-rgb), .6)); }
    .fl-login-orb::after {
      content: ""; position: absolute; inset: -9px; border-radius: 50%;
      border: 1px solid rgba(var(--fl-accent-rgb), .45); opacity: 0;
    }
    .fl-login[data-state="checking"] .fl-login-orb::after, .fl-login[data-state="pending"] .fl-login-orb::after { animation: fl-orb-pulse 1.8s ease-out infinite; }
    .fl-login[data-state="ok"] .fl-login-orb::before, .fl-login[data-state="off"] .fl-login-orb::before {
      position: absolute; right: -3px; bottom: -3px; width: 26px; height: 26px; border-radius: 50%;
      font: 800 14px/26px -apple-system, BlinkMacSystemFont, sans-serif; text-align: center;
      box-shadow: 0 0 0 3px #111219;
    }
    .fl-login[data-state="ok"] .fl-login-orb::before { content: "✓"; background: #4dd8ae; color: #062319; }
    .fl-login[data-state="off"] .fl-login-orb::before { content: "!"; background: #ef3ca6; color: #2a0618; }
    @keyframes fl-orb-pulse { 0% { transform: scale(.88); opacity: .9; } 100% { transform: scale(1.32); opacity: 0; } }
    .fl-login .fl-stage-title { margin: 12px 0 8px; font-size: 30px; }
    .fl-login .fl-stage-desc { max-width: 460px; margin: 0 auto; }
    .fl-login .fl-stage-actions { justify-content: center; margin-top: 20px; }
    #flGoUpload { display: inline-flex; align-items: center; justify-content: center; min-width: 200px; height: 46px; border-radius: 12px; font-size: 15px; }
    #tabLogin .fl-login-controls {
      margin: 0; padding: 22px 34px 28px;
      border: 0; border-top: 1px solid rgba(255,255,255,.07); border-radius: 0;
      background: rgba(0,0,0,.18); box-shadow: none;
    }
    #tabLogin .fl-login-controls > h2 {
      margin: 0 0 14px; font-size: 12px; font-weight: 600; letter-spacing: .08em; color: rgba(255,255,255,.5);
    }
    #tabLogin .fl-login-controls > h2::after { display: none; }
    #tabLogin .side-list { display: grid; gap: 10px; }
    #tabLogin .side-list button, #tabLogin .login-choices button { height: 46px; border-radius: 12px; font-size: 15px; }
    html[data-fl-login="ok"] #tabLogin #loginSunoBtn:disabled { display: none; }
    #tabLogin #clearBtn:enabled { color: #ffb8d2; border-color: rgba(239,60,166,.32); background: rgba(239,60,166,.07); }
    #tabLogin #clearBtn:enabled:hover { color: #fff; border-color: rgba(239,60,166,.6); background: rgba(239,60,166,.16); }
    #tabLogin .fl-login-controls .hint { text-align: left; }
    html[data-fl-tab="tabLogin"] { --fl-accent: #38c8f0; --fl-accent-rgb: 56,200,240; }
    .fl-login[data-state="ok"] { --fl-accent: #4dd8ae; --fl-accent-rgb: 77,216,174; }
    .fl-login[data-state="pending"] { --fl-accent: #f2a93b; --fl-accent-rgb: 242,169,59; }
    .fl-login[data-state="off"] { --fl-accent: #ef3ca6; --fl-accent-rgb: 239,60,166; }
    .fl-login[data-state="checking"] .fl-stage-live i, .fl-login[data-state="pending"] .fl-stage-live i { animation: fl-blink 1.2s ease-in-out infinite; }
    .fl-stage-actions { display: flex; flex-wrap: wrap; gap: 10px; margin-top: 14px; }
    .fl-stage-actions:not(:has(> :not(.hidden))) { display: none; }
    #tabLogin .side-list { display: grid; gap: 10px; }
    .tabs .tab-btn[data-tab="tabLogin"] { position: relative; }
    .tabs .tab-btn[data-tab="tabLogin"]::after {
      content: ""; position: absolute; top: 9px; right: 11px; width: 7px; height: 7px; border-radius: 50%;
      background: rgba(255,255,255,.3);
    }
    html[data-fl-login="ok"] .tabs .tab-btn[data-tab="tabLogin"]::after { background: #4dd8ae; box-shadow: 0 0 8px rgba(77,216,174,.7); }
    html[data-fl-login="pending"] .tabs .tab-btn[data-tab="tabLogin"]::after { background: #f2a93b; box-shadow: 0 0 8px rgba(242,169,59,.7); }
    html[data-fl-login="off"] .tabs .tab-btn[data-tab="tabLogin"]::after { background: #ef3ca6; box-shadow: 0 0 8px rgba(239,60,166,.7); }
    header .status.fl-login-link { cursor: pointer; }
    header .status.fl-login-link:hover { border-color: rgba(var(--fl-accent-rgb), .5); }
    .fl-sr-only { position: absolute; width: 1px; height: 1px; margin: -1px; padding: 0; overflow: hidden; clip: rect(0 0 0 0); white-space: nowrap; border: 0; }
    .fl-stage {
      position: relative;
      overflow: hidden;
      padding: 22px 26px 22px;
      background:
        radial-gradient(420px 260px at 88% -10%, rgba(var(--fl-accent-rgb), .16), transparent 70%),
        rgba(255,255,255,.03);
    }
    .fl-stage[data-state="failed"] { --fl-accent: #ef3ca6; --fl-accent-rgb: 239,60,166; }
    .fl-stage[data-state="done"] { --fl-accent: #4dd8ae; --fl-accent-rgb: 77,216,174; }
    .fl-stage[data-state="limited"] { --fl-accent: #f2a93b; --fl-accent-rgb: 242,169,59; }
    .fl-stage[data-state="login"] { --fl-accent: #7768ff; --fl-accent-rgb: 119,104,255; }
    .fl-stage-head {
      display: flex; align-items: center; justify-content: space-between; gap: 12px;
      color: rgba(255,255,255,.62);
      font: 500 12px/1.4 var(--mono);
      letter-spacing: .08em;
      text-transform: uppercase;
    }
    .fl-stage-live { display: inline-flex; align-items: center; gap: 6px; letter-spacing: .04em; }
    .fl-stage-live i { width: 6px; height: 6px; border-radius: 50%; background: var(--fl-accent); box-shadow: 0 0 9px var(--fl-accent); }
    .fl-stage[data-state="running"] .fl-stage-live i { animation: fl-blink 1.2s ease-in-out infinite; }
    .fl-stage-copy { margin-top: 18px; }
    .fl-stage-tag {
      display: inline-flex; padding: 4px 9px;
      color: var(--fl-accent);
      border: 1px solid rgba(var(--fl-accent-rgb), .34);
      border-radius: 999px;
      background: rgba(var(--fl-accent-rgb), .1);
      font-size: 12px; font-weight: 700;
    }
    .fl-stage-title { margin: 10px 0 6px; font-size: 28px; font-weight: 760; line-height: 1.15; letter-spacing: -.03em; color: var(--text); }
    .fl-stage-desc { margin: 0; color: rgba(255,255,255,.7); font-size: 14px; line-height: 1.65; }
    #flStage .dropzone {
      min-height: 0;
      margin: 18px 0 0;
      padding: 10px 12px;
      display: grid;
      grid-template-columns: 40px minmax(0, 1fr) auto;
      grid-template-areas: "icon title action" "icon sub action";
      column-gap: 12px;
      row-gap: 2px;
      align-items: center;
      text-align: left;
      border: 1px dashed rgba(255,255,255,.18);
      border-radius: 13px;
      background: rgba(255,255,255,.045);
      box-shadow: inset 0 1px 0 rgba(255,255,255,.035);
      transform: none;
    }
    #flStage .dropzone:hover, #flStage .dropzone:focus { border-color: rgba(var(--fl-accent-rgb), .6); background: rgba(var(--fl-accent-rgb), .08); box-shadow: none; transform: none; }
    #flStage .dropzone.dragover { border-style: solid; border-color: var(--fl-accent); background: rgba(var(--fl-accent-rgb), .14); box-shadow: 0 0 0 4px rgba(var(--fl-accent-rgb), .12); }
    #flStage .dropzone .dz-icon {
      grid-area: icon; width: 40px; height: 40px; margin: 0;
      border-radius: 10px; font-size: 17px;
      background: var(--brand-grad);
      box-shadow: 0 6px 16px rgba(114,82,245,.32);
    }
    #flStage .dropzone .dz-title { grid-area: title; font-size: 14px; font-weight: 700; color: var(--text); }
    #flStage .dropzone .dz-sub { grid-area: sub; margin: 0; font-size: 12px; color: rgba(255,255,255,.58); }
    #flStage .dropzone .dz-file {
      grid-area: title; margin: 0; padding: 0; display: block;
      background: none; border-radius: 0;
      color: var(--text); font-size: 14px; font-weight: 700;
      white-space: nowrap; overflow: hidden; text-overflow: ellipsis; word-break: normal;
    }
    #flStage .dropzone .fl-track-meta { grid-area: sub; font: 12px/1.4 var(--mono); color: rgba(255,255,255,.58); }
    #flStage .dropzone::after {
      content: "选择文件";
      grid-area: action;
      padding: 5px 11px;
      border: 1px solid rgba(255,255,255,.14);
      border-radius: 999px;
      color: rgba(255,255,255,.75);
      font-size: 12px; font-weight: 650;
    }
    #flStage[data-has-file] .dropzone .dz-title, #flStage[data-has-file] .dropzone .dz-sub { display: none; }
    #flStage[data-has-file] .dropzone::after { content: "更换"; }
    .fl-wave { height: 56px; margin: 14px 2px 8px; display: flex; align-items: center; gap: 4px; }
    .fl-wave i {
      flex: 1; min-width: 2px; height: 30%;
      border-radius: 999px;
      background: linear-gradient(180deg, var(--fl-accent), rgba(var(--fl-accent-rgb), .28));
      opacity: .22;
      transform-origin: center;
      transition: opacity .3s ease, height .4s ease;
    }
    #flStage[data-has-file] .fl-wave i { opacity: .34; }
    #flStage .fl-wave i.on { opacity: .95; }
    #flStage[data-state="running"] .fl-wave i { animation: fl-wave-pulse 2.8s ease-in-out infinite alternate; }
    #flStage[data-state="running"] .fl-wave i:nth-child(3n) { animation-delay: -.8s; }
    #flStage[data-state="running"] .fl-wave i:nth-child(4n) { animation-delay: -1.6s; }
    #flStage .progress-text {
      margin: 0;
      min-height: 20px;
      display: flex; align-items: center;
      color: rgba(255,255,255,.84);
      font: 13px/1.6 -apple-system, BlinkMacSystemFont, "PingFang SC", sans-serif;
      font-variant-numeric: tabular-nums;
    }
    #flStage .progress-text::before {
      content: ""; flex: 0 0 auto;
      width: 5px; height: 5px; margin-right: 8px;
      border-radius: 50%;
      background: var(--fl-accent); box-shadow: 0 0 9px var(--fl-accent);
    }
    #flStage[data-state="running"] .progress-text::after {
      content: ""; flex: 0 0 auto;
      width: 1px; height: 12px; margin-left: 4px;
      background: var(--fl-accent);
      animation: fl-caret .82s steps(1, end) infinite;
    }
    #flStage .progress-text.done { color: #8ff0cf; }
    #flStage .progress-text.failed { color: #ff9ed8; }
    #flStage .progress { height: 4px; margin: 8px 0 0; border: 0; background: rgba(255,255,255,.08); box-shadow: none; }
    #flStage .bar {
      background: linear-gradient(90deg, rgba(var(--fl-accent-rgb), .65), var(--fl-accent));
      box-shadow: 0 0 14px rgba(var(--fl-accent-rgb), .64);
      transition: width .6s cubic-bezier(.22,.8,.24,1);
    }
    #flStage .upload-mode-group { margin-top: 16px; padding-top: 16px; border-top: 1px solid var(--line); }
    #flStage .upload-mode-card { min-height: 0; padding: 11px 13px; border-radius: 11px; background: rgba(255,255,255,.035); border-color: rgba(255,255,255,.1); }
    #flStage .upload-mode-option input:checked + .upload-mode-card {
      border-color: rgba(var(--fl-accent-rgb), .55);
      background: rgba(var(--fl-accent-rgb), .12);
      box-shadow: inset 0 0 18px rgba(var(--fl-accent-rgb), .1);
    }
    #flStage .upload-mode-badge { background: rgba(var(--fl-accent-rgb), .9); }
    #flStage .upload-mode-desc { margin-top: 3px; }
    @keyframes fl-wave-pulse { from { transform: scaleY(.72); } to { transform: scaleY(1); } }
    @keyframes fl-caret { 50% { opacity: 0; } }
    @keyframes fl-blink { 50% { opacity: .35; } }
    @media (prefers-reduced-motion: reduce) {
      #flStage[data-state="running"] .fl-wave i, .fl-stage-live i, #flStage .progress-text::after { animation: none; }
      body { transition: none; }
    }
    /* 窄窗口：导航只留编号和两三个字，上传页改单列 */
    @media (max-width: 880px) {
      :root { --fl-nav-w: 92px; }
      .tabs .tab-btn, .tabs .tab-btn[data-tab] { font-size: 12px; min-height: 56px; white-space: nowrap; padding-left: 4px; padding-right: 4px; }
      #tabUpload.active { grid-template-columns: 1fr; }
      header { flex-wrap: wrap; }
      .tabs { overflow-x: hidden; }
      .fl-stage-title { font-size: 23px; }
      .fl-login-card { margin-top: 8px; }
      #tabLogin .fl-login, #tabLogin .fl-login-controls { padding-left: 20px; padding-right: 20px; }
    }

    /* ── #79 历史记录搜索（3.0.2）：只在本机过滤显示，不改历史数据 ── */
    .history-filter-row { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; margin: 0 0 12px; }
    #historySearch { flex: 1 1 260px; min-width: 0; }
    .history-filter { display: inline-flex; flex: 0 0 auto; border: 1px solid var(--line); border-radius: 999px; overflow: hidden; }
    #tabHistory .history-filter button {
      width: auto; min-height: 0; margin: 0; padding: 8px 15px;
      border: 0; border-radius: 0; box-shadow: none;
      background: transparent; color: rgba(255,255,255,.72);
      font-size: 13px; font-weight: 650;
    }
    #tabHistory .history-filter button + button { border-left: 1px solid var(--line); }
    #tabHistory .history-filter button:hover { background: rgba(255,255,255,.06); color: #fff; }
    #tabHistory .history-filter button[aria-pressed="true"], #tabHistory .history-filter button[aria-pressed="true"]:hover { background: rgba(var(--fl-accent-rgb), .24); color: #fff; }
    mark.history-hit { background: rgba(255,209,102,.32); color: inherit; border-radius: 3px; padding: 0 1px; }
    .history-empty-actions { margin-top: 10px; }
    .history-empty-actions button { width: auto; }

    /* ── #80 圣诞节日装饰（3.0.2）：只在上传页，12-18 到 12-26 按本机日期出现，可收起 ── */
    .fl-xmas-tree, .fl-xmas-snow, #flXmasOff { display: none; }
    html.fl-xmas-on #flStage .fl-xmas-tree,
    html.fl-xmas-on #flStage .fl-xmas-snow { display: block; }
    html.fl-xmas-on #flXmasOff { display: inline-flex; }
    html.fl-xmas-on #flStage .fl-stage-head,
    html.fl-xmas-on #flStage .fl-stage-copy { position: relative; z-index: 1; }
    html.fl-xmas-on #flStage .fl-stage-copy { padding-right: 118px; }
    .fl-xmas-tree {
      position: absolute; top: 38px; right: 24px; z-index: 1;
      width: 92px; text-align: center; pointer-events: none;
    }
    .fl-xmas-tree svg { display: block; width: 92px; height: 112px; margin: 0 auto; overflow: visible; filter: drop-shadow(0 6px 14px rgba(0,0,0,.35)); }
    .fl-xmas-greet { display: block; margin-top: 6px; color: #ffd166; font-size: 12px; font-weight: 750; letter-spacing: .08em; white-space: nowrap; }
    .fl-xmas-tree .fl-xmas-star { transform-origin: 46px 10px; animation: fl-xmas-twinkle 2.4s ease-in-out infinite; }
    .fl-xmas-tree .fl-xmas-bulb { animation: fl-xmas-bulb 2.8s ease-in-out infinite; }
    .fl-xmas-tree .fl-xmas-bulb.b2 { animation-delay: .7s; }
    .fl-xmas-tree .fl-xmas-bulb.b3 { animation-delay: 1.4s; }
    .fl-xmas-tree .fl-xmas-bulb.b4 { animation-delay: 2.1s; }
    .fl-xmas-snow {
      position: absolute; left: 0; right: 0; top: 0; height: 230px; z-index: 0; pointer-events: none;
      -webkit-mask-image: linear-gradient(#000 55%, transparent);
      mask-image: linear-gradient(#000 55%, transparent);
    }
    .fl-xmas-snow::before, .fl-xmas-snow::after { content: ""; position: absolute; inset: 0; background-repeat: repeat; }
    .fl-xmas-snow::before {
      opacity: .55;
      background-image:
        radial-gradient(2px 2px at 18px 26px, #fff 50%, transparent 52%),
        radial-gradient(1.6px 1.6px at 92px 118px, #fff 50%, transparent 52%),
        radial-gradient(2.4px 2.4px at 150px 58px, #fff 50%, transparent 52%),
        radial-gradient(1.6px 1.6px at 214px 170px, #fff 50%, transparent 52%);
      background-size: 240px 230px;
      animation: fl-xmas-snow 16s linear infinite;
    }
    .fl-xmas-snow::after {
      opacity: .35;
      background-image:
        radial-gradient(1.4px 1.4px at 46px 80px, #fff 50%, transparent 52%),
        radial-gradient(1.2px 1.2px at 128px 18px, #fff 50%, transparent 52%),
        radial-gradient(1.4px 1.4px at 186px 140px, #fff 50%, transparent 52%);
      background-size: 210px 230px;
      animation: fl-xmas-snow 24s linear infinite;
    }
    #flXmasOff {
      width: auto; min-height: 0; margin: 0; padding: 4px 11px;
      border: 1px solid rgba(255,255,255,.18); border-radius: 999px; box-shadow: none;
      background: transparent; color: rgba(255,255,255,.7);
      font-size: 12px; font-weight: 600;
    }
    #flXmasOff:hover { border-color: rgba(255,209,102,.5); color: #ffd166; }
    @keyframes fl-xmas-snow { from { background-position: 0 0; } to { background-position: 36px 230px; } }
    @keyframes fl-xmas-twinkle { 50% { opacity: .55; transform: scale(.9); } }
    @keyframes fl-xmas-bulb { 50% { opacity: .35; } }
    @media (prefers-reduced-motion: reduce) {
      html.fl-xmas-on #flStage .fl-xmas-snow { display: none; }
      .fl-xmas-tree .fl-xmas-star, .fl-xmas-tree .fl-xmas-bulb { animation: none; }
    }
    @media (max-width: 880px) {
      html.fl-xmas-on #flStage .fl-stage-copy { padding-right: 84px; }
      .fl-xmas-tree { right: 14px; width: 66px; }
      .fl-xmas-tree svg { width: 66px; height: 80px; }
      .fl-xmas-greet { font-size: 11px; letter-spacing: .02em; }
    }
  </style>
</head>
<body>
  <aside id="localBackendOffline" class="hidden" role="alert" style="position:fixed;z-index:30000;top:12px;left:50%;transform:translateX(-50%);width:min(760px,calc(100% - 32px));padding:18px 22px;background:rgba(26,10,22,.92);border:2px solid #ff4fd1;border-radius:16px;box-shadow:0 18px 48px rgba(0,0,0,.6),0 0 24px rgba(255,79,209,.28);color:#f3f4fc;backdrop-filter:blur(18px)">
    <strong>本机后台连接中断</strong>
    <p id="localBackendOfflineText" style="margin:8px 0">软件窗口与本机后台暂时断开，不代表 Suno 账号失效。请先点“一键恢复”；不需要清卡密、清登录或关闭 VPN。</p>
    <div class="row"><button id="localBackendRecoverBtn" class="primary" type="button">一键恢复</button><button id="localBackendExitBtn" type="button">退出此窗口</button></div>
  </aside>
  <aside id="licenseDegradedBar" class="hidden" role="status" style="position:fixed;z-index:9500;bottom:16px;left:50%;transform:translateX(-50%);width:min(680px,calc(100% - 32px));display:flex;flex-wrap:wrap;align-items:center;gap:10px;padding:12px 16px;background:var(--panel, rgba(26,22,48,.94));color:var(--text, #f3f4fc);border:1px solid rgba(var(--fl-accent-rgb, 110,51,240), .45);border-radius:12px;box-shadow:0 12px 32px rgba(0,0,0,.35);font-size:13px">
    <span id="licenseDegradedText" style="flex:1;min-width:220px">卡密没有问题，暂时连不上授权服务器，正在重新连接…</span>
    <button id="licenseDegradedRetryBtn" class="primary" type="button">重试</button>
  </aside>
  <div id="licenseOverlay" class="hidden">
    <div class="lic-card">
      <div class="lic-brand">
        <div class="mark">风</div>
        <div class="name">风聆<span>Studio</span></div>
        <span id="licenseVersion" class="lic-version"></span>
      </div>
      <h2 class="lic-title">激活风聆Studio</h2>
      <p class="lic-sub">首次使用请输入卡密激活。一卡一机，绑定当前电脑。</p>
      <p id="licenseGoogleHelperTip" class="google-helper-tip" style="margin:0 0 16px"><strong>Google 登录：</strong>请使用 Chrome 或 Edge，并先安装“风聆Studio 登录助手”；激活进入软件后按页面提示操作，无需输入配对码。邮箱登录无需助手。</p>

      <span class="lic-field-label">本机机器码</span>
      <div class="lic-machine">
        <code id="licenseMachineId">读取中…</code>
        <button id="licenseCopyBtn" class="lic-copy" type="button">复制</button>
      </div>
      <p class="lic-note">一卡一机。换电脑请把上面这串机器码发给客服解绑后再激活。</p>

      <span class="lic-field-label">卡密</span>
      <input id="licenseKeyInput" type="text" placeholder="输入卡密，如 MTH-XXXX-XXXX-XXXX-XXXX" autocomplete="off" spellcheck="false">
      <button id="licenseActivateBtn" class="primary" type="button">激活</button>
      <button id="legacyLicenseImportBtn" class="secondary hidden" type="button" style="width:100%;margin-top:8px">继承旧版卡密</button>
      <div id="licenseError" class="lic-error hidden"></div>
      <button id="licenseRetryBtn" class="primary hidden" type="button" style="width:100%;margin-top:12px">重试</button>
      <button id="licenseSupportCopyBtn" class="secondary" type="button" style="width:100%;margin-top:12px">一键自检并复制给智能客服</button>
      <button id="licenseFaqBtn" class="secondary" type="button" style="width:100%;margin-top:8px">常见问题与自助排障</button>
      <button id="licenseOpenSupportBtn" class="secondary hidden" type="button" style="width:100%;margin-top:8px">打开智能客服</button>
    </div>
  </div>
  <header>
    <div class="brand"><div class="mark">风</div><div>风聆Studio</div><span id="versionBadge" class="version-badge hidden"></span></div>
    <div class="header-actions">
      <div id="licenseChip" class="status hidden"><span class="dot ok"></span><span id="licenseText"></span></div>
      <div class="status"><span id="loginDot" class="dot"></span><span id="loginText">检查登录中</span></div>
      <button id="changeLicenseBtn" class="hidden" type="button" title="清除本机激活后输入另一张卡密">更换卡密</button>
      <button id="checkUpdateBtn" type="button" title="检查软件更新">检查更新</button>
    </div>
  </header>
  <div id="updateBar" class="update-bar hidden" role="status">
    <span id="updateBarText">发现新版本</span>
    <button id="updateBarBtn" type="button">一键更新</button>
    <button id="updateCancelBtn" type="button" class="hidden">取消下载</button>
    <button id="updateBarClose" type="button" class="update-bar-close" aria-label="关闭">×</button>
  </div>
  <div id="updateDialog" class="update-dialog hidden" role="dialog" aria-modal="true" aria-labelledby="updateDialogTitle">
    <div class="update-dialog-card">
      <h2 id="updateDialogTitle">发现新版本</h2>
      <p id="updateDialogVersions" class="update-dialog-versions"></p>
      <ul id="updateDialogNotes" class="update-dialog-notes"></ul>
      <div id="updateDialogProgress" class="update-dialog-progress hidden">
        <div id="updateDialogPercent" class="update-dialog-percent">0%</div>
        <div id="updateDialogTrack" class="update-dialog-track" role="progressbar" aria-label="更新进度"
             aria-valuemin="0" aria-valuemax="100" aria-valuenow="0"><div id="updateDialogFill" class="update-dialog-fill"></div></div>
        <p id="updateDialogPhase" class="update-dialog-phase"></p>
      </div>
      <p id="updateDialogError" class="update-dialog-error hidden"></p>
      <div class="update-dialog-actions">
        <button id="updateDialogLater" type="button">稍后</button>
        <button id="updateDialogCancel" type="button" class="hidden">取消更新</button>
        <button id="updateDialogInstall" type="button" class="primary">立即更新</button>
      </div>
    </div>
  </div>
  <nav class="tabs" aria-label="风聆Studio 功能页">
    <button class="tab-btn" type="button" data-tab="tabLogin">Suno 登录</button>
    <button class="tab-btn active" type="button" data-tab="tabUpload">上传</button>
    <button class="tab-btn" type="button" data-tab="tabLyrics">歌词转换</button>
    <button class="tab-btn" type="button" data-tab="tabDownload">Suno 下载</button>
    <button class="tab-btn" type="button" data-tab="tabStems">分轨与伴奏</button>
    <button class="tab-btn" type="button" data-tab="tabCleanup">清理碎片</button>
    <button class="tab-btn" type="button" data-tab="tabHistory">上传历史</button>
    <button class="tab-btn" type="button" data-tab="tabSupport">自检与客服</button>
  </nav>
  <main>
    <div id="tabLogin" class="tab-panel">
      <!-- 3.0 登录页：居中卡片。上半状态区只读顶部登录点和文字；下半是原上传页右栏整块搬来的登录区，id 和逻辑都没改。 -->
      <div class="fl-login-card">
      <section id="flLogin" class="fl-login" data-state="checking">
        <h2 class="fl-sr-only">Suno 账号状态</h2>
        <div class="fl-login-top" aria-hidden="true"><span>Suno 账号</span><span class="fl-stage-live"><i></i><span id="flLoginLive">检查中</span></span></div>
        <div class="fl-login-orb" aria-hidden="true"><svg viewBox="0 0 40 40" fill="currentColor"><rect x="5" y="15" width="4" height="10" rx="2"/><rect x="12" y="9" width="4" height="22" rx="2"/><rect x="19" y="4" width="4" height="32" rx="2"/><rect x="26" y="11" width="4" height="18" rx="2"/><rect x="33" y="16" width="4" height="8" rx="2"/></svg></div>
        <span id="flLoginTag" class="fl-stage-tag">检查中</span>
        <p id="flLoginTitle" class="fl-stage-title" role="status" aria-live="polite">正在检查 Suno 登录</p>
        <p id="flLoginDesc" class="fl-stage-desc">稍等几秒，软件在确认这台电脑上的 Suno 连接。</p>
        <div class="fl-stage-actions"><button id="flGoUpload" class="primary hidden" type="button">去上传 →</button></div>
      </section>
      <section class="panel fl-login-controls">
        <h2>登录与账号 <span class="help-tip"><button class="help-tip-trigger" type="button" aria-label="Google 登录助手使用说明" aria-expanded="false" aria-controls="mainGoogleHelperTip">i</button><span id="mainGoogleHelperTip" class="help-tip-content" role="tooltip">先点“安装登录助手”，再点“连接 Suno 账号”→“Google 登录”，在打开的 Chrome 或 Edge 完成登录即可。软件会自动连接，无需输入配对码；邮箱登录不用安装助手。</span></span></h2>
        <div class="side-list">
          <button id="loginSunoBtn" class="primary" type="button">连接 Suno 账号</button>
          <button id="clearBtn" class="hidden" type="button">断开 Suno 连接</button>
        </div>
        <div id="loginChoicePanel" class="login-choices hidden">
          <button id="googleLoginBtn" class="primary" type="button">Google 登录（推荐）</button>
          <button id="emailLoginBtn" type="button">邮箱登录</button>
        </div>
        <div id="connectGuide" class="connect-guide hidden" role="status" aria-live="polite">
          <ol class="connect-steps" aria-label="连接 Suno 的三步">
            <li id="connectStepBrowser" data-state="todo"><span class="step-dot" aria-hidden="true"></span><span class="step-label">1. 浏览器</span><span id="connectStepBrowserText" class="step-text"></span></li>
            <li id="connectStepHelper" data-state="todo"><span class="step-dot" aria-hidden="true"></span><span class="step-label">2. 登录助手</span><span id="connectStepHelperText" class="step-text"></span></li>
            <li id="connectStepAccount" data-state="todo"><span class="step-dot" aria-hidden="true"></span><span class="step-label">3. Suno 账号</span><span id="connectStepAccountText" class="step-text"></span></li>
          </ol>
          <p id="connectNext" class="connect-next hidden"></p>
          <button id="getChromeBtn" class="hidden" type="button">打开 Chrome 官方下载页 ↗</button>
        </div>
        <p id="connectTip" class="hint hidden"></p>
        <p id="loginGuide" class="hint" role="status"></p>
        <p id="helperState" class="helper-state hint hidden"><span class="mini-dot"></span><span id="helperStateText"></span></p>
        <div id="helperDetails" class="helper-tools">
          <button id="installHelperBtn" type="button">安装 Google 登录助手（Chrome 商店） ↗</button>
          <button id="continueHelperLoginBtn" type="button" class="primary hidden">已安装，继续连接 Suno</button>
          <button id="restartGoogleLoginBtn" type="button" class="hidden">旧页面已处理，重新开始连接</button>
          <button id="cleanupLegacyHelperBtn" class="hidden" type="button" style="width:100%;margin-top:8px">打开扩展管理页，删除旧助手</button>
          <p id="helperGuide" class="hint hidden" style="text-align:left"></p>
        </div>
        <p id="browserHint" class="hint"></p>
      </section>
      </div>
    </div>

    <div id="tabUpload" class="tab-panel active">
      <section id="flStage" class="panel fl-stage" data-state="idle">
        <h2 class="fl-sr-only">上传音频</h2>
        <!-- 3.0.2 #80 圣诞节日装饰：纯装饰层，不接收点击，日期和开关由页面末尾脚本决定。 -->
        <div class="fl-xmas-snow" aria-hidden="true"></div>
        <div class="fl-xmas-tree" aria-hidden="true">
          <svg viewBox="0 0 92 112" xmlns="http://www.w3.org/2000/svg" focusable="false">
            <polygon class="fl-xmas-star" points="46,1 49.6,8.4 57.6,9.2 51.6,14.6 53.4,22.4 46,18.4 38.6,22.4 40.4,14.6 34.4,9.2 42.4,8.4" fill="#ffd166"/>
            <polygon points="46,18 70,50 22,50" fill="#2bb57a"/>
            <polygon points="46,34 78,74 14,74" fill="#23a36b"/>
            <polygon points="46,52 86,98 6,98" fill="#1f8f5f"/>
            <path d="M28 46 Q46 56 64 44 M20 70 Q46 82 72 68 M14 94 Q46 106 80 92" fill="none" stroke="#ffd166" stroke-opacity=".55" stroke-width="1.6" stroke-linecap="round"/>
            <rect x="40" y="98" width="12" height="12" rx="2" fill="#8a5a3b"/>
            <circle class="fl-xmas-bulb" cx="38" cy="42" r="3.2" fill="#ef3ca6"/>
            <circle class="fl-xmas-bulb b2" cx="56" cy="62" r="3.4" fill="#9fe4ff"/>
            <circle class="fl-xmas-bulb b3" cx="32" cy="80" r="3.6" fill="#ffd166"/>
            <circle class="fl-xmas-bulb b4" cx="62" cy="88" r="3.6" fill="#ff6b6b"/>
            <circle class="fl-xmas-bulb b2" cx="46" cy="72" r="3" fill="#ffffff"/>
          </svg>
          <span class="fl-xmas-greet">圣诞快乐</span>
        </div>
        <!-- 3.0 状态区：只读页面已有的真实状态（文件、登录、运行、结果），不发请求、不改上传逻辑。 -->
        <div class="fl-stage-head" aria-hidden="true"><span id="flStageStep">01 / 选择歌曲</span><span class="fl-stage-live"><i></i><span id="flStageLive">待命</span></span></div>
        <div class="fl-stage-copy">
          <span id="flStageTag" class="fl-stage-tag">等待歌曲</span>
          <p id="flStageTitle" class="fl-stage-title" role="status" aria-live="polite">把歌曲拖进来</p>
          <p id="flStageDesc" class="fl-stage-desc">支持 mp3、wav、m4a、aif、aiff，选好后会先检查格式。</p>
          <div class="fl-stage-actions"><button id="flGoLogin" class="hidden" type="button">去 Suno 登录 →</button><button id="flXmasOff" type="button" aria-label="收起圣诞装饰，今年不再显示">收起圣诞装饰</button></div>
        </div>
        <form id="uploadForm">
          <div id="dropZone" class="dropzone" tabindex="0">
            <div class="dz-icon">♪</div>
            <div class="dz-title">把音频拖到这里，或点击选择文件</div>
            <div class="dz-sub">支持 mp3 / wav / m4a / aif / aiff</div>
            <div id="dzFileName" class="dz-file hidden"></div>
            <div id="flTrackMeta" class="fl-track-meta hidden"></div>
          </div>
          <input id="audio" name="audio" type="file" accept="audio/*" class="hidden">
          <div id="flWave" class="fl-wave" aria-hidden="true"></div>
          <div class="progress"><div id="bar" class="bar"></div></div>
          <div id="progressText" class="progress-text">等待任务。</div>
          <fieldset class="upload-mode-group">
            <legend>上传方式 <span class="help-tip"><button class="help-tip-trigger" type="button" aria-label="上传方式说明" aria-expanded="false" aria-controls="uploadModeHelp">i</button><span id="uploadModeHelp" class="help-tip-content" role="tooltip">快速上传适合日常翻唱和 Cover。完美上传更注重保持原曲旋律和完整听感，用时更长；平台繁忙时可能需要等待或重试。</span></span></legend>
            <div class="upload-mode-grid">
              <label class="upload-mode-option">
                <input type="radio" name="uploadMode" value="fast" checked>
                <span class="upload-mode-card">
                  <span class="upload-mode-title">快速上传 <span class="upload-mode-badge">推荐</span></span>
                  <span class="upload-mode-desc">适合日常翻唱</span>
                </span>
              </label>
              <label class="upload-mode-option">
                <input type="radio" name="uploadMode" value="perfect">
                <span class="upload-mode-card">
                  <span class="upload-mode-title">完美上传</span>
                  <span class="upload-mode-desc">保留原曲听感 · 用时较长</span>
                </span>
              </label>
            </div>
          </fieldset>
          <label>标题</label>
          <input id="title" name="title" type="text" placeholder="不填则使用文件名">
          <div class="row" style="margin-top:14px">
            <button id="startBtn" class="primary" type="submit">开始上传</button>
            <button id="stopBtn" class="red" type="button" disabled>停止</button>
            <label class="hint" title="上传成功、分轨完成时轻响两声；关掉后两边都不响"><input id="uploadSoundEnabled" type="checkbox" checked> 完成提示音</label>
            <button id="openResultBtn" type="button">打开结果</button>
          </div>
        </form>
        <div id="runSafetyHint" class="hint hidden">上传期间已防止空闲休眠，请保持网络连接且不要合盖。</div>
        <div id="rateLimitCard" class="rate-limit-card hidden" role="note" aria-labelledby="rateLimitTitle">
          <h3 id="rateLimitTitle">Suno 暂时限制请求</h3>
          <p id="rateLimitWaitInstruction" class="rate-limit-instruction hidden" role="status" aria-live="polite">正在等待自动重试，请不要暂停、不要停止，也不要关闭软件。</p>
          <p>这条提示不表示卡密失效或音频损坏。请不要反复点击上传，也不要同时反复扫描记录。</p>
          <p id="rateLimitCountdown" class="rate-limit-countdown" aria-live="off"></p>
          <p id="rateLimitTiming"></p>
          <p id="rateLimitNext"></p>
          <p id="rateLimitNotice" role="status" aria-live="polite"></p>
          <button id="rateLimitCopyBtn" type="button">复制限流问题给智能客服</button>
        </div>
        <div id="errBox" class="errbox hidden"></div>
        <button id="copyDiagnosticBtn" class="support-action hidden primary" type="button">复制本次问题给智能客服</button>
        <button id="exportDiagnosticBtn" class="support-action hidden" type="button">导出诊断报告</button>
      </section>
    </div>

    <div id="tabSupport" class="tab-panel">
      <section class="panel wide">
        <h2>自检与客服</h2>
        <div class="side-list">
          <button id="supportFaqBtn" type="button">常见问题与自助排障</button>
          <button id="selfCheckBtn" class="primary" type="button">一键自检并复制</button>
          <button id="openCustomerSupportBtn" class="hidden" type="button">打开智能客服</button>
          <button id="sideExportDiagnosticBtn" type="button">导出完整诊断报告</button>
        </div>
        <p id="selfCheckStatus" class="hint">出现问题时点一次，再把已复制的文字粘贴给智能客服。</p>
        <p id="helperCompatibilitySummary" class="hint" role="status" aria-live="polite">正在核对助手与 Suno 连接状态…</p>
        <details><summary>登录助手版本与更新说明</summary>
          <p id="helperCompatibilityDetails" class="hint" style="white-space:pre-line">尚未取得助手信息；未知不代表已有上传、下载不可用。</p>
        </details>
      </section>
    </div>

    <div id="tabCleanup" class="tab-panel">
      <section class="panel wide">
        <h2>清理碎片</h2>
        <div class="cleanup-sections">
        <article class="cleanup-section">
        <h3>临时文件清理 · 本机 <span class="help-tip"><button class="help-tip-trigger" type="button" aria-label="临时文件清理说明" aria-expanded="false" aria-controls="localCleanupHelp">i</button><span id="localCleanupHelp" class="help-tip-content" role="tooltip">只清理允许移除的处理临时文件；保留歌曲、下载文件、卡密与历史。</span></span></h3>
        <div class="side-list">
          <button id="localTempCleanBtn" class="primary" type="button">清理临时文件</button>
        </div>
        <p id="localTempStatus" class="hint">正在统计可释放空间…</p>
        </article>
        <article class="cleanup-section">
        <h3>线上记录清理 · Suno <span class="help-tip"><button class="help-tip-trigger" type="button" aria-label="线上记录清理说明" aria-expanded="false" aria-controls="onlineCleanupHelp">i</button><span id="onlineCleanupHelp" class="help-tip-content" role="tooltip">每轮最多新检查1000条，记住进度，下一轮继续往后；检查新增歌曲可点“从头重新扫描”。每小批最多20条慢速清理、批间等待10秒；遇到限流即停止并保留进度。不清空回收站；本地歌曲、下载文件、卡密和上传历史保留。</span></span></h3>
        <div class="side-list">
          <button id="cleanupScanBtn" type="button">扫描 / 继续下一轮（最多1000条）</button>
          <button id="cleanupResetBtn" type="button">从头重新扫描</button>
          <button id="cleanupDeleteBtn" class="red" type="button">确认清理本批记录</button>
          <button id="cleanupCancelBtn" type="button" disabled>停止后续操作</button>
          <button id="cleanupSupportBtn" type="button">复制清理排障信息</button>
        </div>
        <p class="hint">筛选15秒及以下记录，也可能包含完整短歌。请核对后清理，仅移入 Suno 回收站。</p>
        <p id="cleanupStatus" class="cleanup-result" role="status" aria-live="polite">第一步：扫描记录；第二步：确认清理。完成后会显示已确认清理的条数。</p>
        <div id="cleanupList" class="hint" style="max-height:240px;overflow-y:auto;text-align:left;margin-top:6px;line-height:1.7"></div>
        </article>
        </div>
      </section>
    </div>

    <div id="tabHistory" class="tab-panel">
      <section class="panel wide">
        <div class="history-toolbar">
          <div>
            <h2>上传历史</h2>
            <p id="historySummary" class="hint">记录每次上传任务的结果和链接。</p>
          </div>
          <div class="row">
            <button id="historyRefreshBtn" type="button">刷新</button>
            <button id="legacyHistoryImportBtn" class="hidden" type="button">导入旧版上传历史</button>
            <button id="historyOpenUrlBtn" type="button">打开链接</button>
            <button id="historyRecoverBtn" class="hidden" type="button">尝试恢复歌曲</button>
            <button id="historyOpenFolderBtn" type="button">打开文件夹</button>
            <button id="historyFaqBtn" type="button">常见问题</button>
            <button id="historySelfCheckBtn" type="button">自检并复制</button>
            <button id="historyExportDiagnosticBtn" type="button">导出诊断报告</button>
            <button id="historyClearFailedBtn" class="red" type="button">清除失败历史</button>
          </div>
        </div>
        <div class="history-filter-row">
          <input id="historySearch" type="search" autocomplete="off" spellcheck="false" maxlength="80" aria-label="搜索上传历史" placeholder="搜索歌名、链接或报错">
          <div class="history-filter" role="group" aria-label="按结果筛选">
            <button type="button" data-history-filter="all" aria-pressed="true">全部</button>
            <button type="button" data-history-filter="success" aria-pressed="false">成功</button>
            <button type="button" data-history-filter="failed" aria-pressed="false">失败</button>
          </div>
        </div>
        <div class="history-table-wrap">
          <table>
            <thead>
              <tr>
                <th style="width:150px">时间</th>
                <th>标题</th>
                <th style="width:82px">状态</th>
                <th style="width:90px">歌曲</th>
                <th>结果链接</th>
                <th>消息</th>
              </tr>
            </thead>
            <tbody id="historyBody">
              <tr><td colspan="6"><div class="empty-state">正在读取上传历史。</div></td></tr>
            </tbody>
          </table>
        </div>
      </section>
    </div>

    <div id="tabDownload" class="tab-panel">
      <section class="panel wide">
        <h2>Suno 批量下载 <span class="help-tip"><button class="help-tip-trigger" type="button" aria-label="歌曲同步与批量操作说明" aria-expanded="false" aria-controls="libraryBatchHelp">i</button><span id="libraryBatchHelp" class="help-tip-content" role="tooltip">每次加载20首，可继续加载更多。全选只作用于已加载、符合当前搜索条件的可下载歌曲，不会选中尚未加载的歌曲。下载自动按每批最多10首处理，不消耗 Suno 积分。删除前会确认所选范围，仅移入 Suno 回收站，不动本地文件。</span></span></h2>
        <div class="suno-library" aria-label="Suno 歌曲库">
          <div class="row">
            <button id="sunoLibrarySync" class="primary" type="button">同步我的歌曲</button>
            <button id="sunoLibraryCancel" type="button" disabled>停止同步</button>
            <input id="sunoLibrarySearch" type="search" autocomplete="off" aria-label="搜索已同步歌曲" placeholder="搜索已同步的歌曲">
          </div>
          <p id="sunoLibraryStatus" class="hint" role="status" aria-live="polite">连接 Suno 后，点击“同步我的歌曲”。</p>
          <div id="sunoLibraryFilterNotice" class="library-filter-notice hidden">
            <p id="sunoLibraryFilterSummary" role="status" aria-live="polite" aria-atomic="true"></p>
            <button id="sunoLibraryClearSearch" type="button">清除筛选，显示全部</button>
          </div>
          <div class="library-batch-toolbar" role="group" aria-label="歌曲批量操作">
            <div class="library-batch-group" role="group" aria-label="选择歌曲">
              <button id="sunoLibrarySelectAll" type="button" disabled>全选当前结果</button>
              <button id="sunoLibraryInvertSelection" type="button" disabled>反选当前结果</button>
              <button id="sunoLibrarySelectNone" type="button" disabled>取消全部选择</button>
            </div>
            <div class="library-batch-group library-batch-actions" role="group" aria-label="处理所选歌曲">
              <button id="sunoLibraryDownload" class="primary" type="button" disabled>批量下载</button>
              <button id="sunoLibraryDeleteSelected" class="red" type="button" disabled>批量删除</button>
              <button id="sunoLibraryBatchStop" type="button" disabled>停止批量操作</button>
            </div>
            <p id="sunoLibrarySelection" class="hint" aria-live="polite">已选 0 首</p>
          </div>
          <p id="sunoLibraryBatchStatus" class="hidden" role="status" aria-live="polite" aria-atomic="true"></p>
          <div id="sunoLibrarySongs" class="suno-library-songs" aria-label="可下载歌曲"></div>
          <div class="row"><button id="sunoLibraryMore" type="button" disabled>加载更多歌曲</button></div>
        </div>
        <form id="sunoDownloadForm" novalidate>
          <details class="download-link-alternative"><summary>也可以粘贴 Suno 链接下载</summary>
          <span class="help-tip"><button class="help-tip-trigger" type="button" aria-label="粘贴歌曲链接说明" aria-expanded="false" aria-controls="sunoDownloadInputHelp">i</button><span class="help-tip-content" role="tooltip" id="sunoDownloadInputHelp">一次最多10首，不必填满。也可一次粘贴多行链接，自动填入空位。支持完整歌曲链接和分享短链接。</span></span>
          <div class="download-links">
            <div class="download-link-row"><label for="sunoDownloadUrl">链接 1</label><input id="sunoDownloadUrl" type="text" inputmode="url" maxlength="2048" autocomplete="off" spellcheck="false" aria-describedby="sunoDownloadInputHelp" placeholder="https://suno.com/song/… 或 https://suno.com/s/…"></div>
            <div class="download-link-row"><label for="sunoDownloadUrl2">链接 2</label><input id="sunoDownloadUrl2" type="text" inputmode="url" maxlength="2048" autocomplete="off" spellcheck="false" placeholder="可选，粘贴另一首歌曲链接"></div>
            <div class="download-link-row"><label for="sunoDownloadUrl3">链接 3</label><input id="sunoDownloadUrl3" type="text" inputmode="url" maxlength="2048" autocomplete="off" spellcheck="false" placeholder="可选，粘贴另一首歌曲链接"></div>
            <div class="download-link-row"><label for="sunoDownloadUrl4">链接 4</label><input id="sunoDownloadUrl4" type="text" inputmode="url" maxlength="2048" autocomplete="off" spellcheck="false" placeholder="可选，粘贴另一首歌曲链接"></div>
            <div class="download-link-row"><label for="sunoDownloadUrl5">链接 5</label><input id="sunoDownloadUrl5" type="text" inputmode="url" maxlength="2048" autocomplete="off" spellcheck="false" placeholder="可选，粘贴另一首歌曲链接"></div>
            <div class="download-link-row"><label for="sunoDownloadUrl6">链接 6</label><input id="sunoDownloadUrl6" type="text" inputmode="url" maxlength="2048" autocomplete="off" spellcheck="false" placeholder="可选"></div>
            <div class="download-link-row"><label for="sunoDownloadUrl7">链接 7</label><input id="sunoDownloadUrl7" type="text" inputmode="url" maxlength="2048" autocomplete="off" spellcheck="false" placeholder="可选"></div>
            <div class="download-link-row"><label for="sunoDownloadUrl8">链接 8</label><input id="sunoDownloadUrl8" type="text" inputmode="url" maxlength="2048" autocomplete="off" spellcheck="false" placeholder="可选"></div>
            <div class="download-link-row"><label for="sunoDownloadUrl9">链接 9</label><input id="sunoDownloadUrl9" type="text" inputmode="url" maxlength="2048" autocomplete="off" spellcheck="false" placeholder="可选"></div>
            <div class="download-link-row"><label for="sunoDownloadUrl10">链接 10</label><input id="sunoDownloadUrl10" type="text" inputmode="url" maxlength="2048" autocomplete="off" spellcheck="false" placeholder="可选"></div>
          </div>
          <button id="sunoDownloadStart" class="primary" type="submit">下载以上链接</button>
          </details>
          <div class="download-destination" role="group" aria-label="下载保存文件夹">
            <div class="download-destination-info">
              <strong>歌曲保存到 <span class="help-tip"><button class="help-tip-trigger" type="button" aria-label="保存文件夹说明" aria-expanded="false" aria-controls="downloadFolderHelp">i</button><span id="downloadFolderHelp" class="help-tip-content" role="tooltip">选好后会记住，下次打开继续使用。本批歌曲统一保存到这里；下载期间如需更换，请先完成或取消下载。</span></span></strong>
              <p id="sunoDownloadFolder" class="hint" style="overflow-wrap:anywhere" aria-live="polite">正在读取保存位置…</p>
              <p id="sunoDownloadFolderHint" class="hint">本批歌曲统一保存到这里；选好后会记住，下次打开继续使用。</p>
            </div>
            <button id="sunoDownloadChooseFolder" type="button" disabled>选择保存文件夹</button>
          </div>
          <div class="row" style="margin-top:14px;align-items:end;flex-wrap:wrap">
            <div style="min-width:180px">
              <label for="sunoDownloadFormat">保存格式 <span class="help-tip"><button class="help-tip-trigger" type="button" aria-label="下载音频格式说明" aria-expanded="false" aria-controls="downloadFormatHelp">i</button><span id="downloadFormatHelp" class="help-tip-content" role="tooltip">WAV 为格式转换，不会提升源音频音质。单首最长12分钟。</span></span></label>
              <select id="sunoDownloadFormat"><option value="mp3">MP3 · 192 kbps</option><option value="wav">WAV · 16-bit PCM</option></select>
            </div>
            <button id="sunoDownloadCancel" class="red" type="button" disabled>全部取消</button>
            <button id="sunoDownloadRetryFailed" type="button" disabled>仅重试失败歌曲</button>
          </div>
        </form>
        <div class="progress" role="progressbar" aria-label="当前下载阶段" aria-valuemin="0" aria-valuemax="100" id="sunoDownloadProgress"><div id="sunoDownloadBar" class="bar"></div></div>
        <p id="sunoDownloadStatus" class="progress-text" role="status" aria-live="polite">等待下载。</p>
        <p id="sunoDownloadDetail" class="hint"></p>
        <div id="sunoDownloadError" class="errbox hidden" role="alert"></div>
        <div id="sunoDownloadJobs" class="download-jobs" aria-label="每首歌曲的下载进度"></div>
        <div class="row" style="margin-top:14px;flex-wrap:wrap">
          <button id="sunoDownloadOpenFolder" type="button" disabled>打开保存位置</button>
          <button id="sunoDownloadCopySupport" type="button" disabled>复制排障信息给客服</button>
        </div>
        <details class="hint">
          <summary>开源组件与许可证</summary>
          <p>MP3 编码使用 lameenc 1.8.4（LGPL-3.0-or-later）及 LAME 3.100；音频解密使用 cryptography 48.0.1（Apache-2.0 或 BSD-3-Clause），并使用 cffi 2.1.1、pycparser 3.0。</p>
          <p>完整许可证、对应组件源码及替换说明随安装包附带，位于应用包内 Contents/Resources/third-party/download/NOTICE.txt。</p>
        </details>
      </section>
    </div>

    <div id="tabStems" class="tab-panel">__FENGLING_STEM_PANEL__</div>

    <div id="tabLyrics" class="tab-panel">
      <section class="panel wide">
        <h2>歌词转换</h2>
        <div class="row">
          <div style="width:180px">
            <label>模式</label>
            <select id="lyricsMode">
              <option value="homophone" selected>同音字改写（版权规避）</option>
              <option value="mandarin_pinyin">国语转拼音</option>
              <option value="cantonese_pinyin">粤语转拼音</option>
              <option value="english_soundalike">英文谐音改写</option>
              <option value="fetch_lyrics">按歌名抓歌词</option>
              <option value="structure_lyrics">结构化打标签</option>
              <option value="prompt_generate">生成提示词</option>
            </select>
          </div>
          <button id="lyricsConvertBtn" class="green" type="button" style="margin-top:26px">转换</button>
          <button id="lyricsCopyBtn" type="button" style="margin-top:26px">复制结果</button>
        </div>
        <div class="lyrics-grid" style="margin-top:12px">
          <div>
            <label>原歌词 / 描述</label>
            <textarea id="lyricsInput" placeholder="粘贴歌词"></textarea>
          </div>
          <div>
            <label>结果</label>
            <textarea id="lyricsOutput" readonly></textarea>
          </div>
        </div>
      </section>
    </div>
  </main>
  <div id="supportFaqModal" class="faq-overlay hidden" role="dialog" aria-modal="true" aria-labelledby="supportFaqTitle">
    <section class="faq-dialog">
      <div class="faq-head">
        <div class="faq-head-copy">
          <h2 id="supportFaqTitle">常见问题与自助排障</h2>
          <p>根据软件当前状态推荐一个主题，也可以自行选择。</p>
        </div>
        <button id="supportFaqCloseBtn" class="faq-close" type="button" aria-label="关闭">×</button>
      </div>
      <div class="faq-body">
        <div id="supportFaqTopicList" class="faq-topic-list" aria-label="常见问题主题"></div>
        <article class="faq-content">
          <h3 id="supportFaqTopicTitle">正在读取…</h3>
          <p id="supportFaqTopicSummary" class="faq-summary"></p>
          <ol id="supportFaqSteps" class="faq-steps"></ol>
          <div id="supportFaqActions" class="faq-actions"></div>
        </article>
      </div>
      <div class="faq-foot">打开帮助只会显示说明；自检、导出、登录、安装或打开链接都需要你再点一次按钮。</div>
    </section>
  </div>
  <script id="helpTipScript">
    // A single body-level popup avoids clipping inside scrolling song lists.
    (() => {
      const popup = document.createElement('div');
      popup.className = 'help-tip-popup';
      popup.id = 'helpTipPopup';
      popup.setAttribute('role', 'tooltip');
      popup.hidden = true;
      document.body.appendChild(popup);
      let active = null, pinned = false, hideTimer = null;
      const triggerAt = target => target?.closest?.('.help-tip-trigger');
      const clearTimer = () => { clearTimeout(hideTimer); hideTimer = null; };
      function close() {
        clearTimer();
        if (active) {
          active.setAttribute('aria-expanded', 'false');
          active.removeAttribute('aria-describedby');
        }
        active = null; pinned = false; popup.hidden = true;
      }
      function position() {
        if (!active || !active.isConnected || !active.getClientRects().length) { close(); return; }
        const box = active.getBoundingClientRect();
        if (box.bottom < 0 || box.top > window.innerHeight || box.right < 0 || box.left > window.innerWidth) { close(); return; }
        const width = popup.offsetWidth, height = popup.offsetHeight;
        const left = Math.max(12, Math.min(box.left, window.innerWidth - width - 12));
        let top = box.bottom + 8;
        if (top + height > window.innerHeight - 12) top = box.top - height - 8;
        popup.style.left = left + 'px';
        popup.style.top = Math.max(12, top) + 'px';
      }
      function show(button, pin = false) {
        const content = document.getElementById(button.getAttribute('aria-controls'));
        if (!content || !content.classList.contains('help-tip-content')) return;
        clearTimer();
        if (active !== button) close();
        active = button; pinned = pin;
        popup.textContent = content.textContent.trim();
        popup.hidden = false;
        button.setAttribute('aria-expanded', 'true');
        button.setAttribute('aria-describedby', popup.id);
        position();
      }
      function scheduleHide() {
        clearTimer();
        if (pinned) return;
        hideTimer = setTimeout(() => {
          if (active && document.activeElement !== active && !popup.matches(':hover') && !active.matches(':hover')) close();
        }, 150);
      }
      document.addEventListener('pointerover', event => {
        if (popup.contains(event.target)) { clearTimer(); return; }
        const button = triggerAt(event.target);
        if (button && active !== button) show(button);
        else if (button) clearTimer();
      });
      document.addEventListener('pointerout', event => {
        if (triggerAt(event.target) || popup.contains(event.target)) scheduleHide();
      });
      document.addEventListener('focusin', event => {
        const button = triggerAt(event.target);
        if (button && active !== button) show(button);
      });
      document.addEventListener('focusout', event => {
        if (triggerAt(event.target)) scheduleHide();
      });
      document.addEventListener('click', event => {
        const button = triggerAt(event.target);
        if (button) {
          // Help inside a form/label must never submit or select a song.
          event.preventDefault(); event.stopPropagation();
          if (active === button && pinned) close(); else show(button, true);
        } else if (!popup.contains(event.target)) close();
      }, true);
      document.addEventListener('keydown', event => {
        if (event.key === 'Escape' && active) { close(); event.stopPropagation(); }
      }, true);
      window.addEventListener('resize', close);
      document.addEventListener('scroll', event => {
        if (event.target !== popup) {
          const pageScroll = event.target === document || event.target === document.body || event.target === document.documentElement;
          if (pageScroll && active && document.activeElement === active) position(); else close();
        }
      }, true);
      new MutationObserver(() => { if (active && !active.isConnected) close(); })
        .observe(document.body, { childList: true, subtree: true });
    })();
  </script>
  <script>
    const $ = (id) => document.getElementById(id);
    let pollTimer = null;
    let historyItems = [];
    let selectedHistoryId = "";
    if (document.documentElement?.dataset?.flOs === "windows" && $("historyRecoverBtn")) {
      const retryMp3 = document.createElement("button");
      retryMp3.id = "historyRetryMp3Btn";
      retryMp3.type = "button";
      retryMp3.className = "hidden";
      retryMp3.textContent = "补下载 MP3";
      $("historyRecoverBtn").before(retryMp3);
    }
    let historyQuery = "";
    let historyStatusFilter = "all";
    let loginReady = false;
    let jobRunning = false;
    let googleLoginActive = false;
    let googleLoginWaitingUntil = 0;
    let uploadStarting = false;
    let rateLimitState = null;

    function rateLimitRemaining(state, now) {
      if (!state) return 0;
      const elapsed = Math.max(0, (now - state.receivedAt) / 1000);
      return Math.max(0, Math.ceil(state.remainingSeconds - elapsed));
    }
    function normalizedRateLimit(raw, now, localNow) {
      if (!raw || typeof raw !== "object" || raw.errorCode !== "SERVICE_BUSY"
          || ![409, 429].includes(Number(raw.httpStatus))) return null;
      const seconds = Number(raw.remainingSeconds);
      if (!Number.isFinite(seconds) || seconds < 0) return null;
      const remaining = raw.active === true ? Math.ceil(seconds) : 0;
      const retryAt = Number(raw.retryAt);
      return {
        remainingSeconds: remaining,
        receivedAt: now,
        localRetryAt: localNow + remaining * 1000,
        retryAt: Number.isFinite(retryAt) ? retryAt : 0,
        httpStatus: Number(raw.httpStatus),
        autoRetryScheduled: raw.autoRetryScheduled === true,
        waitSource: raw.waitSource === "server" ? "server" : "client",
        supportId: /^[A-Z0-9-]{1,40}$/.test(String(raw.supportId || "")) ? String(raw.supportId) : "",
      };
    }
    function uploadIsBlocked() {
      return jobRunning || uploadStarting || !loginReady
        || rateLimitRemaining(rateLimitState, performance.now()) > 0;
    }
    function syncUploadControls() {
      $("startBtn").disabled = uploadIsBlocked();
    }
    function formatRetryClock(timestamp) {
      const date = new Date(timestamp);
      if (Number.isNaN(date.getTime())) return "倒计时结束后";
      return [date.getHours(), date.getMinutes(), date.getSeconds()]
        .map((part) => String(part).padStart(2, "0")).join(":");
    }
    function renderRateLimit() {
      const card = $("rateLimitCard");
      if (!card) return;
      card.classList.toggle("hidden", !rateLimitState);
      syncUploadControls();
      if (!rateLimitState) return;
      const seconds = rateLimitRemaining(rateLimitState, performance.now());
      const waiting = seconds > 0;
      const autoWaiting = jobRunning && loginReady && rateLimitState.autoRetryScheduled === true;
      card.classList.toggle("ready", !waiting);
      $("rateLimitWaitInstruction").classList.toggle("hidden", !autoWaiting);
      $("rateLimitTitle").textContent = autoWaiting ? "Suno 暂时限流，正在等待自动重试" : waiting
        ? "Suno 暂时限制请求（" + rateLimitState.httpStatus + "）"
        : "本次等待时间已结束，请勿连续重试";
      $("rateLimitCountdown").textContent = waiting
        ? "还需等待 " + Math.floor(seconds / 60) + " 分 " + seconds % 60 + " 秒"
        : "已到最早重试时间";
      const basis = rateLimitState.waitSource === "server" ? "按 Suno 返回的等待时间" : "按软件的保护性等待时间";
      $("rateLimitTiming").textContent = basis + "，最早可于本机时间 "
        + formatRetryClock(rateLimitState.localRetryAt) + " 再试。这不代表 Suno 届时一定恢复。";
      $("rateLimitNext").textContent = autoWaiting
        ? "请耐心等待，无需再次点击上传。如确实需要结束本次任务，仍可点“停止”。倒计时只是最早重试时间，不保证 Suno 届时恢复。"
        : !loginReady ? "Suno 登录状态需要重新确认，请先重新连接账号。本页不代表会自动重试。"
        : jobRunning ? "正在核对任务状态，尚未确认下一次自动重试；请不要重复点击上传。"
        : "当前任务没有在运行，不会自动重试。等待结束后，可重新选择同一文件，只点击一次“开始上传”。";
      const notice = waiting ? "" : (autoWaiting
        ? "等待已结束，任务将按节奏继续；这不是上传成功提示。"
        : !loginReady ? "请先重新连接 Suno，再核对原任务状态。"
        : jobRunning ? "正在核对任务状态，请勿重复提交。"
        : "现在可以手动重试一次。若仍失败，请复制问题给智能客服。");
      if ($("rateLimitNotice").textContent !== notice) $("rateLimitNotice").textContent = notice;
    }
    function applyRateLimit(raw) {
      const previous = rateLimitState;
      rateLimitState = normalizedRateLimit(raw, performance.now(), Date.now());
      if (previous && rateLimitState && previous.retryAt === rateLimitState.retryAt
          && rateLimitState.remainingSeconds === 0) {
        // 到期后保留本次截止时刻；等待中则每次按新响应校正本机时刻和单调倒计时。
        rateLimitState.localRetryAt = previous.localRetryAt;
      }
      renderRateLimit();
    }

    function switchTab(tabId) {
      document.querySelectorAll(".tab-btn").forEach((btn) => {
        btn.classList.toggle("active", btn.dataset.tab === tabId);
      });
      document.querySelectorAll(".tab-panel").forEach((panel) => {
        panel.classList.toggle("active", panel.id === tabId);
      });
      if (tabId === "tabHistory") refreshHistory();
    }
    function setLogin(ok, text, detail) {
      loginReady = !!ok;
      $("loginDot").className = ok ? "dot ok" : "dot";
      $("loginText").textContent = text;
      $("loginText").title = detail || text || "";
      syncUploadControls();
      const main = $("loginSunoBtn");
      const change = $("clearBtn");
      if (main) {
        main.textContent = main.__fenglingRefreshing ? "正在恢复 Suno 连接…" : ok ? "Suno 已连接" : "连接 Suno 账号";
        main.disabled = !!ok || !!main.__fenglingRefreshing;
      }
      if (ok) {
        googleLoginActive = false;
        googleLoginWaitingUntil = 0;
        if ($("googleLoginBtn")) {
          $("googleLoginBtn").__fenglingLoginAttempt = null;
          $("googleLoginBtn").disabled = false;
        }
        if ($("restartGoogleLoginBtn")) $("restartGoogleLoginBtn").classList.add("hidden");
        if ($("loginChoicePanel")) $("loginChoicePanel").classList.add("hidden");
        if ($("helperState")) $("helperState").classList.add("hidden");
        if ($("cleanupLegacyHelperBtn")) $("cleanupLegacyHelperBtn").classList.add("hidden");
        if ($("continueHelperLoginBtn")) $("continueHelperLoginBtn").classList.add("hidden");
        // 连上后清掉连接过程中的旧提示，避免“已连接”下方还挂着“请安装助手”。
        if ($("loginGuide")) $("loginGuide").textContent = "";
        const helperGuide = $("helperGuide");
        if (helperGuide && helperGuide.dataset && ["install", "migration"].includes(helperGuide.dataset.kind)) {
          helperGuide.textContent = "";
          helperGuide.dataset.kind = "";
          helperGuide.classList.add("hidden");
        }
      }
      if (change) change.classList.toggle("hidden", !ok);
      // 已连接时不再摆着“安装登录助手”，免得客户以为还差一步；断开或过期后自动出现。
      const install = $("installHelperBtn");
      if (install) install.classList.toggle("hidden", !!ok);
      renderRateLimit();
    }
    function setHelperState(kind, text) {
      const box = $("helperState");
      const label = $("helperStateText");
      if (!box || !label) return;
      box.classList.remove("hidden", "ok", "warn");
      if (kind) box.classList.add(kind);
      label.textContent = text || "";
    }
    function showLegacyHelperCleanup(show) {
      const button = $("cleanupLegacyHelperBtn");
      if (button) button.classList.toggle("hidden", !show);
    }
    function helperMigrationMessage(helper) {
      if (!helper || !helper.detected) return "";
      if (helper.manualInstalled && helper.storeInstalled && helper.migrationRequired) {
        return "检测到多个登录助手：点“打开扩展管理页，删除旧助手”，只保留来源是“Chrome 网上应用店”的那个。软件不会自动删除助手。";
      }
      if (helper.migrationRequired) {
        return "检测到可能冲突的旧助手：点“打开扩展管理页，删除旧助手”，删掉写着“已从其他来源安装”的旧版。软件不会自动删除助手。";
      }
      if (helper.duplicateDetected) {
        return "检测到多个登录助手：请在扩展管理页只保留一个风聆登录助手（优先保留来源是“Chrome 网上应用店”的那个）。版本与更新说明见“自检与客服”。";
      }
      return "";
    }
    function applyHelperStatus(helper) {
      const migrationMessage = helperMigrationMessage(helper);
      if (migrationMessage) {
        setHelperState("warn", migrationMessage);
        showLegacyHelperCleanup(true);
        $("helperGuide").textContent = migrationMessage;
        $("helperGuide").dataset.kind = "migration";
        $("helperGuide").classList.remove("hidden");
        return;
      }
      if ($("helperGuide") && $("helperGuide").dataset.kind === "migration") {
        $("helperGuide").textContent = "";
        $("helperGuide").dataset.kind = "";
        $("helperGuide").classList.add("hidden");
      }
      if (helper && helper.detected && !helper.compatible) {
        // 太旧的助手要删掉再装商店版：保留“打开扩展管理页”按钮，和三步引导一致。
        showLegacyHelperCleanup(true);
        setHelperState("warn", "此助手版本太旧，无法完成安全连接：请删掉它，再装商店版；不需要重装风聆Studio。");
        return;
      }
      showLegacyHelperCleanup(false);
      if (!googleLoginActive) {
        $("helperState").classList.add("hidden");
        return;
      }
      if (!helper || !helper.detected) {
        setHelperState("", "尚未检测到 Google 登录助手");
        return;
      }
      const browser = helper.browserName ? (" · " + helper.browserName) : "";
      if (helper.currentPairing) {
        setHelperState("ok", "助手与风聆已连接" + browser + "；Suno 登录以上方状态为准");
      } else {
        setHelperState("", "已检测到助手" + browser + "，正在确认本次登录");
      }
    }
    function applyHelperCompatibility(view) {
      const summary = $("helperCompatibilitySummary");
      const details = $("helperCompatibilityDetails");
      if (!summary || !details) return;
      view = view && typeof view === "object" ? view : {};
      const meta = view.details || {};
      summary.textContent = view.message || "助手能力尚未确认；不代表已有上传、下载不可用。";
      details.textContent = [
        "风聆Studio：" + (meta.appVersion || "未取得"),
        (meta.helperVersionSource === "paired-record" ? "当前账号配对助手：" : "近期报到助手：") + (meta.helperVersion || "未取得"),
        "安装来源：" + (meta.installationSource || "未知"),
        meta.updateGuidance || "安装来源尚未确认，请先核对扩展管理页。"
      ].join("\n");
    }
    function setRunning(running) {
      jobRunning = !!running;
      syncUploadControls();
      $("stopBtn").disabled = !running;
      document.querySelectorAll('input[name="uploadMode"]').forEach((input) => {
        input.disabled = jobRunning;
      });
      const hint = $("runSafetyHint");
      if (hint) hint.classList.toggle("hidden", !running);
      renderRateLimit();
      // 进度条与进度文字由 applyProgress() 依据真实日志更新，这里不再假 100%。
    }
    // ── 真实上传进度：解析 dev_backend 日志 ──
    // progressState 用于记录上传阶段起始时间戳以估算 ETA。
    var progressState = { uploadStartTs: 0, uploadStartX: 0 };
    function resetProgress() {
      progressState = { uploadStartTs: 0, uploadStartX: 0 };
      lastCustomerError = null;
      const bar = $("bar");
      const txt = $("progressText");
      if (bar) bar.style.width = "0";
      if (txt) { txt.classList.remove("done", "failed"); txt.textContent = "等待任务。"; }
      const eb = $("errBox");
      if (eb) { eb.classList.add("hidden"); eb.textContent = ""; }
      const exportBtn = $("exportDiagnosticBtn");
      if (exportBtn) exportBtn.classList.add("hidden");
      const copyBtn = $("copyDiagnosticBtn");
      if (copyBtn) copyBtn.classList.add("hidden");
    }
    function fmtEta(sec) {
      sec = Math.max(0, Math.round(sec));
      if (sec >= 60) {
        const m = Math.floor(sec / 60);
        const s = sec % 60;
        return s > 0 ? ("约 " + m + " 分 " + s + " 秒") : ("约 " + m + " 分");
      }
      return "约 " + sec + " 秒";
    }
    function friendlyFailure(logs) {
      logs = logs || "";
      // 先判最终业务拒绝；日志中可能有一次已自动恢复的 401，不能因此掩盖真正失败原因。
      if (/copyrighted lyrics|audible_magic|upload_failure_lyrics_copyright|Suno 拒绝/i.test(logs)) {
        return "当前音频被 Suno 拒绝，请更换音频后再试";
      }
      if (/Full Song 任务已从 Suno 队列中消失|Full Song 导出未完成|Full Song 已渲染，但未在 Suno 作品库中找到/i.test(logs)) {
        return "Suno 没有完成最终作品生成，当前进度已保留；稍后重新选择同一文件可继续";
      }
      if (/429|rate limit|too many requests/i.test(logs)) {
        return "Suno 暂时限制了请求，恢复时间尚未确认；请停止重复提交，稍后只重试一次";
      }
      if (/409|conflict|任务冲突/i.test(logs)) {
        return "Suno 返回请求冲突，具体原因尚未确认；请先查看是否有任务正在进行，仍失败时复制排障信息";
      }
      if (/403|forbidden/i.test(logs)) {
        return "Suno 拒绝了本次请求，请重新连接 Suno 账号后再试";
      }
      // 客户电脑不应承担开发环境依赖。运行组件缺失属于安装包问题，绝不能
      // 再把 “No such file ... ffprobe” 伪装成客户 MP3 损坏。
      if (/no such file or directory[^\n]*(?:ffprobe|ffmpeg)|安装包缺少[^\n]*ffmpeg|没有找到 ffmpeg|缺少音频处理组件/i.test(logs)) {
        return "软件运行组件不完整，请重新安装最新版后再试";
      }
      // [2026-07-19 分类修复] 文件损坏/格式不受支持优先于网络判定：
      // 日志常驻的防空闲休眠提示带"网络连接"字样，曾把损坏音频的解码失败误判成网络异常。
      if (/moov atom not found|invalid data found|无法读取音频|音频解码失败|解码失败|decode\s*失败|ffprobe|ffmpeg/i.test(logs)) {
        return "音频文件已损坏或格式不受支持，请重新下载或导出后再试";
      }
      if (/网络|timeout|超时|Connection|无法连接|SSL|urlopen/i.test(logs)) {
        return "网络连接异常，恢复网络后重新选择同一文件可继续";
      }
      if (/no space left|ENOSPC|磁盘空间不足/i.test(logs)) {
        return "电脑磁盘空间不足，请清理空间后重试";
      }
      if (/401|Unauthorized|登录已过期|登录.*无效/i.test(logs)) {
        return "Suno 登录已过期，请重新连接账号后再试";
      }
      return "上传失败，请导出诊断报告后联系客服";
    }
    // 从日志解析阶段/段数/百分比/ETA。running：任务是否在跑；code：结束退出码（0 成功，<0 停止，>0 失败）。
    // [2026-07-19 体验修复] ⑦：finalStatus 是后端写史后的最终裁决——只有
    // Suno 最终状态 complete + 歌曲地址有效 + 时长校验通过才是 success；
    // 退出码 0 但裁决失败时不显示 100%，裁决未落地前显示"正在校验结果…"。
    function computeProgress(logs, running, code, finalStatus, summary) {
      logs = logs || "";
      finalStatus = finalStatus || "";
      summary = summary || {};
      const hasDecode = /\[解码\]/.test(logs);
      const hasSlice = /\[切片\]/.test(logs);
      const hasRender = /\[渲染\]/.test(logs);
      const hasError = /\[错误\]/.test(logs);
      // [2026-07-19 默认整曲] 整曲模式（fast-restore）不产生 [切片]/[上传 X/Y] 行，
      // 用 [智能上传]/[智能恢复]/[智能校验] 映射进度；一旦出现 [回退] 标记，
      // 说明已进入兜底流程，旧的整曲行一律忽略，改由切片的 [上传 X/Y] 驱动。
      const hasFallback = /\[回退\]/.test(logs);
      const smartPrep = !hasFallback && /\[智能上传\]/.test(logs);
      const smartPreDone = smartPrep && /\[智能上传\]\s*\d+X\s*文件完成/.test(logs);
      const smartRender = !hasFallback && (/\[智能恢复\]\s*正在提交云端渲染/.test(logs) || /\[智能校验\]/.test(logs));
      // 取最后一条 [上传 X/Y]
      let lastX = 0, lastY = 0;
      const upRe = /\[上传\s*(\d+)\/(\d+)\]/g;
      let m;
      while ((m = upRe.exec(logs)) !== null) {
        lastX = parseInt(m[1], 10);
        lastY = parseInt(m[2], 10);
      }
      // 切片进度：最后一条“第 N 段”
      let lastSliceN = 0;
      const sliceRe = /\[切片\]\s*第\s*(\d+)\s*段/g;
      while ((m = sliceRe.exec(logs)) !== null) {
        lastSliceN = parseInt(m[1], 10);
      }
      // 已完成段数 = “片段上传完成”出现次数（并发下比“开始上传”的段号准得多；含续传跳过的段）
      const doneCount = (logs.match(/片段上传完成/g) || []).length
                      + (logs.match(/跳过已上传段/g) || []).length;

      // 终态优先
      if (!running && code !== null && code !== undefined) {
        if (code === 0) {
          // [2026-07-19 体验修复] ⑦：100% 只在最终裁决 success 后出现
          if (finalStatus === "success") {
            if (String(summary.libraryExportStatus || "").toLowerCase() === "pending") {
              return { pct: 100, text: "作品已生成 · 正在准备可 Cover 的歌曲页面", state: "done" };
            }
            return { pct: 100, text: "上传完成 · 100%", state: "done" };
          }
          if (finalStatus === "failed") {
            return { pct: 0, text: "云端最终处理未完成，请重新上传", state: "failed" };
          }
          return { pct: 99, text: "正在校验结果…", state: "" };
        }
        if (code < 0) {
          return { pct: 0, text: "已停止", state: "failed" };
        }
        // 失败给「人话」原因，绝不暴露内部处理细节
        var reason = friendlyFailure(logs);
        return { pct: 0, text: reason, state: "failed" };
      }

      // 阶段判定：渲染 > 上传 > 整曲 > 切片 > 解码
      let stage, pct = 0, text;
      if (hasRender || smartRender) {
        stage = "render";
      } else if (lastY > 0) {
        stage = "upload";
      } else if (smartPrep) {
        stage = "smart";
      } else if (hasSlice) {
        stage = "slice";
      } else if (hasDecode) {
        stage = "decode";
      } else {
        stage = "init";
      }

      if (stage === "render") {
        pct = 95;                          // 收尾阶段 90–99%
        text = "即将完成…";
      } else if (stage === "upload") {
        // 上传阶段 12–90%：按【已完成段数 doneCount】而非“开始上传”的段号（并发下后者虚高）
        const total = Math.max(lastY, doneCount);   // 切碎绕版权会动态加段，取较大值防超 100%
        const frac = total > 0 ? Math.min(1, doneCount / total) : 0;
        pct = 12 + frac * 78;
        // ETA：进上传阶段起记录时间戳与起始【完成数】
        const now = Date.now();
        if (progressState.uploadStartTs === 0) {
          progressState.uploadStartTs = now;
          progressState.uploadStartX = doneCount;
        }
        let eta = "计算中…";
        const doneSinceStart = doneCount - progressState.uploadStartX;
        const elapsed = (now - progressState.uploadStartTs) / 1000;
        if (doneSinceStart >= 2 && elapsed > 1) {
          const perSeg = elapsed / doneSinceStart;
          eta = fmtEta(perSeg * Math.max(0, total - doneCount));
        } else if (doneCount >= 2 && elapsed > 1) {
          const perSeg = elapsed / Math.max(1, doneSinceStart || 1);
          eta = fmtEta(perSeg * Math.max(0, total - doneCount));
        }
        text = "上传中 · " + Math.round(pct) + "% · 预计剩余 " + eta;
      } else if (stage === "smart") {
        // 整曲模式：本地预处理→整曲上传给两档平滑进度，不暴露变速/拦截细节
        pct = smartPreDone ? 55 : 12;
        text = "上传中…";
      } else if (stage === "slice") {
        // 预处理阶段 0–12%（对客户统一显示「准备中」，不暴露切片细节）
        pct = lastSliceN > 0 ? Math.min(11, 3 + lastSliceN * 0.5) : 3;
        text = "准备中…";
      } else if (stage === "decode") {
        pct = 2;
        text = "准备中…";
      } else {
        pct = running ? 1 : 0;
        text = running ? "准备中…" : "等待任务。";
      }
      return { pct: pct, text: text, state: "" };
    }
    // 从日志里【只】挑出诊断/报错行给运营方看；护城河行（切片/段号/文件名）一律过滤。
    // 白名单：命中才留；黑名单：即使命中白名单也剔除（双保险，绝不漏切片手法）。
    function extractDiagnostics(logs) {
      logs = logs || "";
      const white = /\[错误\]|\[登录\]|\[退出\]|401|403|Unauthorized|未授权|网络|超时|timeout|无法连接|连接失败|缺少|依赖|ffmpeg|没有可用的\s*Suno|请先点|请先登录|异常|解码失败/i;
      // 护城河硬词：命中即整行丢弃（宁可少显示，绝不泄漏切碎绕版权/并发/续传等手法与内部路径）
      const black = /准备上传片段|片段上传完成|跳过已上传段|切片|片段|切碎|载体|分段|第\s*\d+\/\d+\s*段|标准合包|标准自适应|降级|补救|指标|绕版权|版权|并发|静点|percentile|PCM|续传|manifest|uploadId|policy|quota|gate|retry|carrier|shard|part\d|\.wav|\.mp3|\.m4a|\.aif|\/api\/|\/Users\/|\.jinyin/i;
      const seen = {};
      const out = [];
      (logs.split(/\r?\n/)).forEach(function (raw) {
        let ln = raw.trim();
        if (!ln) return;
        // 截掉可能夹带内部接口地址/原始响应的尾巴
        ln = ln.replace(/(接口[:：].*|返回[:：].*)$/, "").trim();
        if (white.test(ln) && !black.test(ln) && !seen[ln]) { seen[ln] = 1; out.push(ln); }
      });
      return out.slice(-12).join("\n");
    }
    function normalizedCustomerError(raw, fallbackMessage) {
      raw = raw && typeof raw === "object" ? raw : {};
      const actions = Array.isArray(raw.actions)
        ? raw.actions.map((item) => String(item || "").trim()).filter(Boolean).slice(0, 3)
        : [];
      return {
        stage: String(raw.stage || "问题检查"),
        message: String(raw.message || fallbackMessage || "操作没有完成。"),
        actions: actions.length ? actions : ["点下方按钮复制本次问题给智能客服"],
        errorCode: String(raw.errorCode || "UNKNOWN"),
        requestId: String(raw.requestId || ""),
        supportId: String(raw.supportId || ""),
        networkDetail: String(raw.networkDetail || ""),
        retryable: !!raw.retryable,
      };
    }
    function renderCustomerError(box, raw, fallbackMessage) {
      if (!box) return;
      if (!raw && !fallbackMessage) {
        box.classList.add("hidden");
        box.replaceChildren();
        return;
      }
      const error = normalizedCustomerError(raw, fallbackMessage);
      const title = document.createElement("div");
      title.className = "errbox-title";
      title.textContent = "⚠️ 操作没有完成";
      const stage = document.createElement("div");
      stage.className = "customer-error-stage";
      stage.textContent = "发生在：" + error.stage;
      const message = document.createElement("div");
      message.className = "customer-error-message";
      message.textContent = "原因：" + error.message;
      const actionTitle = document.createElement("div");
      actionTitle.textContent = "请这样处理：";
      const actions = document.createElement("ol");
      actions.className = "customer-error-actions";
      error.actions.forEach((item) => {
        const li = document.createElement("li");
        li.textContent = item;
        actions.appendChild(li);
      });
      const meta = document.createElement("div");
      meta.className = "customer-error-meta";
      const metaItems = ["错误代码：" + error.errorCode];
      if (error.networkDetail) metaItems.push("网络细分：" + error.networkDetail);
      if (error.requestId) metaItems.push("请求编号：" + error.requestId);
      if (error.supportId) metaItems.push("排障编号：" + error.supportId);
      metaItems.push(error.retryable ? "可以按上面步骤重试" : "请先处理原因，不要反复重试");
      meta.textContent = metaItems.join(" · ");
      box.replaceChildren(title, stage, message, actionTitle, actions, meta);
      box.classList.remove("hidden");
    }
    function applyProgress(logs, running, code, finalStatus, summary) {
      const p = computeProgress(logs, running, code, finalStatus, summary);
      const bar = $("bar");
      const txt = $("progressText");
      if (bar) bar.style.width = Math.max(0, Math.min(100, p.pct)) + "%";
      if (txt) {
        txt.textContent = p.text;
        txt.classList.remove("done", "failed");
        if (p.state) txt.classList.add(p.state);
      }
      // 报错时在下方弹出诊断详情（仅诊断行，方便运营排障）
      const eb = $("errBox");
      if (eb) {
        if (p.state === "failed") {
          renderCustomerError(eb, summary && summary.customerError, p.text);
        } else {
          renderCustomerError(eb, null, "");
        }
      }
      const exportBtn = $("exportDiagnosticBtn");
      if (exportBtn) exportBtn.classList.toggle("hidden", p.state !== "failed");
      const copyBtn = $("copyDiagnosticBtn");
      if (copyBtn) copyBtn.classList.toggle("hidden", p.state !== "failed");
    }
    // 对客户只暴露一行「状态文字」，绝不显示后端原始日志（保护切片/上传处理细节）
    function showMsg(text, failed) {
      const txt = $("progressText");
      if (!txt) return;
      txt.classList.remove("done", "failed");
      if (failed) txt.classList.add("failed");
      txt.textContent = text;
    }
    function updateSelectedFileName() {
      const files = $("audio").files || [];
      const el = $("dzFileName");
      if (files.length) {
        el.textContent = files[0].name;
        el.classList.remove("hidden");
      } else {
        el.textContent = "";
        el.classList.add("hidden");
      }
    }
    async function api(path, options) {
      const res = await fetch(path, options);
      const data = await res.json().catch(() => ({}));
      if (Object.prototype.hasOwnProperty.call(data, "rateLimit")) applyRateLimit(data.rateLimit);
      if (!res.ok || data.ok === false) {
        const err = new Error(data.message || ("请求失败 " + res.status));
        err.errorCode = data.errorCode || "";
        err.supportId = data.supportId || "";
        err.action = data.action || "";
        err.customerError = data.customerError || null;
        err.requestId = data.requestId || "";
        err.networkDetail = data.networkDetail || "";
        err.rateLimit = data.rateLimit || null;
        throw err;
      }
      return data;
    }
    async function loginStatusRead() {
      const controller = new AbortController();
      const timeout = setTimeout(() => controller.abort(), 6000);
      try {
        const result = await api("/api/status", {signal: controller.signal});
        if (!result || typeof result.token !== "boolean" || typeof result.appVersion !== "string") {
          throw new Error("未收到完整连接状态");
        }
        return result;
      }
      finally { clearTimeout(timeout); }
    }
    let supportFaqTopics = [];
    let supportFaqActiveTopicId = "general";
    let supportFaqPreviousFocus = null;
    const supportFaqActionTargets = Object.freeze({
      "self-check": "selfCheckBtn",
      "export-diagnostics": "sideExportDiagnosticBtn",
      "open-support": "openCustomerSupportBtn",
      "connect-suno": "loginSunoBtn",
      "install-helper": "installHelperBtn",
      "check-update": "checkUpdateBtn",
      "open-result": "openResultBtn"
    });
    function closeSupportFaq() {
      $("supportFaqModal").classList.add("hidden");
      const previous = supportFaqPreviousFocus;
      supportFaqPreviousFocus = null;
      if (previous && previous.isConnected && typeof previous.focus === "function") {
        previous.focus();
      }
    }
    function runSupportFaqAction(actionId) {
      const normalizedActionId = String(actionId || "");
      const licenseVisible = !$("licenseOverlay").classList.contains("hidden");
      const targetId = normalizedActionId === "self-check" && licenseVisible
        ? "licenseSupportCopyBtn"
        : supportFaqActionTargets[normalizedActionId];
      const target = targetId ? $(targetId) : null;
      if (!target) return;
      closeSupportFaq();
      // 登录区在“Suno 登录”页；从客服页点“连接 Suno / 安装助手”时先切过去，免得点了像没反应。
      if (["connect-suno", "install-helper"].includes(normalizedActionId) && !licenseVisible) switchTab("tabLogin");
      target.click();
    }
    function renderSupportFaqTopic(topicId) {
      const topic = supportFaqTopics.find((item) => item.id === topicId)
        || supportFaqTopics.find((item) => item.id === "general")
        || supportFaqTopics[0];
      if (!topic) return;
      supportFaqActiveTopicId = topic.id;
      $("supportFaqTopicTitle").textContent = topic.title || "常见问题";
      $("supportFaqTopicSummary").textContent = topic.summary || "";
      const steps = $("supportFaqSteps");
      steps.replaceChildren();
      (topic.steps || []).forEach((text) => {
        const item = document.createElement("li");
        item.textContent = String(text || "");
        steps.appendChild(item);
      });
      const actions = $("supportFaqActions");
      actions.replaceChildren();
      (topic.actions || []).forEach((action) => {
        const button = document.createElement("button");
        button.type = "button";
        button.textContent = String(action.title || "继续");
        button.addEventListener("click", () => runSupportFaqAction(action.id));
        actions.appendChild(button);
      });
      $("supportFaqTopicList").querySelectorAll("button").forEach((button) => {
        button.classList.toggle("active", button.dataset.topicId === topic.id);
      });
    }
    function renderSupportFaqTopics() {
      const list = $("supportFaqTopicList");
      list.replaceChildren();
      supportFaqTopics.forEach((topic) => {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "faq-topic-btn";
        button.dataset.topicId = String(topic.id || "");
        button.textContent = String(topic.title || "常见问题");
        button.addEventListener("click", () => renderSupportFaqTopic(topic.id));
        list.appendChild(button);
      });
    }
    async function openSupportFaq() {
      const modal = $("supportFaqModal");
      supportFaqPreviousFocus = document.activeElement;
      modal.classList.remove("hidden");
      $("supportFaqCloseBtn").focus();
      $("supportFaqTopicTitle").textContent = "正在读取…";
      $("supportFaqTopicSummary").textContent = "";
      $("supportFaqSteps").replaceChildren();
      $("supportFaqActions").replaceChildren();
      try {
        const data = await api("/api/support/faq");
        supportFaqTopics = Array.isArray(data.topics) ? data.topics : [];
        supportFaqActiveTopicId = String(data.recommendedTopicId || "general");
        renderSupportFaqTopics();
        renderSupportFaqTopic(supportFaqActiveTopicId);
      } catch (err) {
        $("supportFaqTopicTitle").textContent = "暂时无法读取帮助";
        $("supportFaqTopicSummary").textContent = (err && err.message) || "请稍后重试。";
      }
    }
    function escapeHtml(value) {
      return String(value ?? "").replace(/[&<>"']/g, (ch) => ({
        "&": "&amp;",
        "<": "&lt;",
        ">": "&gt;",
        '"': "&quot;",
        "'": "&#39;"
      }[ch]));
    }
    function statusLabel(status) {
      return {
        running: "运行中",
        success: "成功",
        failed: "失败",
        stopped: "已停止"
      }[status] || "未知";
    }
    function historyMessage(item) {
      const raw = String((item && item.message) || "");
      if (item && item.status === "success") return raw || "上传完成";
      // 兼容 1.0.1 已写入的旧记录：不能再把“[退出] 退出码=1”当作失败原因。
      if (!raw || /^\[退出\]\s*退出码=/.test(raw)) {
        return friendlyFailure(String((item && item.logs) || "") + "\n" + raw);
      }
      return raw;
    }
    function historyRowMessage(item) {
      let messageText = historyMessage(item);
      // [2026-07-19 体验修复] ④⑤：历史记录标注本次上传账号（成功文案后端已带则不重复）
      const acct = String(item.accountLabel || "");
      if (acct && messageText.indexOf(acct) < 0) {
        messageText = messageText + " · 账号 " + acct;
      }
      return messageText;
    }
    // 3.0.2 #79：关键字高亮。先切片再逐段转义，转义后的实体不会被拆开。
    function highlightHistoryText(value, needle) {
      const raw = String(value ?? "");
      if (!needle) return escapeHtml(raw);
      const lower = raw.toLowerCase();
      if (lower.length !== raw.length) return escapeHtml(raw);
      let out = "";
      let from = 0;
      let at = lower.indexOf(needle, from);
      while (at >= 0) {
        out += escapeHtml(raw.slice(from, at)) + '<mark class="history-hit">' + escapeHtml(raw.slice(at, at + needle.length)) + "</mark>";
        from = at + needle.length;
        at = lower.indexOf(needle, from);
      }
      return out + escapeHtml(raw.slice(from));
    }
    function historyStatusMatches(item) {
      if (historyStatusFilter === "success") return item.status === "success";
      if (historyStatusFilter === "failed") return item.status === "failed" || item.status === "stopped";
      return true;
    }
    function renderHistory() {
      const body = $("historyBody");
      const mp3Button = $("historyRetryMp3Btn");
      if (mp3Button) mp3Button.classList.add("hidden");
      if (!historyItems.length) {
        body.innerHTML = '<tr><td colspan="6"><div class="empty-state">还没有上传历史。</div></td></tr>';
        $("historySummary").textContent = "记录每次上传任务的结果和链接。";
        $("historyRecoverBtn").classList.add("hidden");
        $("historyOpenFolderBtn").disabled = false;
        return;
      }
      const needle = historyQuery.trim().toLowerCase();
      const rows = historyItems.map((item) => ({ item, messageText: historyRowMessage(item) }));
      const visible = rows.filter(({ item, messageText }) => {
        if (!historyStatusMatches(item)) return false;
        if (!needle) return true;
        return [item.time, item.title, item.songUrl, messageText]
          .some((field) => String(field || "").toLowerCase().indexOf(needle) >= 0);
      });
      if (!visible.some(({ item }) => item.id === selectedHistoryId)) {
        selectedHistoryId = visible.length ? (visible[0].item.id || "") : "";
      }
      const successCount = historyItems.filter((item) => item.status === "success").length;
      const failedCount = historyItems.filter((item) => item.status === "failed" || item.status === "stopped").length;
      const selectedItem = historyItems.find((item) => item.id === selectedHistoryId) || null;
      if (mp3Button && selectedItem?.status === "success" && selectedItem.localDownloadStatus === "failed"
          && selectedItem.songUrl && !selectedItem.legacyImported) {
        mp3Button.classList.remove("hidden");
      }
      $("historyRecoverBtn").classList.toggle("hidden", !(selectedItem && selectedItem.recoverableResult));
      $("historyOpenFolderBtn").disabled = selectedItem?.legacyImported === true;
      $("historyClearFailedBtn").textContent = historyItems.some((item) => item.legacyImported)
        ? "清除本版失败历史" : "清除失败历史";
      const filtering = !!needle || historyStatusFilter !== "all";
      $("historySummary").textContent = `共 ${historyItems.length} 条，成功 ${successCount} 条，失败/中断 ${failedCount} 条。` +
        (filtering ? `当前显示 ${visible.length} 条。` : "");
      if (!visible.length) {
        const label = historyQuery.trim();
        const what = label ? `没有找到包含「${escapeHtml(label)}」的记录。` : "这个筛选下没有记录。";
        body.innerHTML = `<tr><td colspan="6"><div class="empty-state">${what}<div class="history-empty-actions"><button id="historySearchClear" type="button">清除搜索和筛选</button></div></div></td></tr>`;
        $("historySearchClear").addEventListener("click", clearHistoryFilters);
        return;
      }
      body.innerHTML = visible.map(({ item, messageText }) => {
        const status = item.status || "unknown";
        // 对客户不暴露段数/切片总时长/本地工作目录（护城河与隐私）；只展示"1 首"与最终歌曲链接
        const countText = (item.clipCount || item.sourceCount) ? "1 首" : "-";
        const secText = "";
        const linkText = item.songUrl || "";
        return `
          <tr class="history-row ${item.id === selectedHistoryId ? "selected" : ""}" data-id="${escapeHtml(item.id || "")}">
            <td class="mono">${highlightHistoryText(item.time || "", needle)}</td>
            <td><div class="clip" title="${escapeHtml(item.title || "")}">${item.title ? highlightHistoryText(item.title, needle) : "-"}</div></td>
            <td><span class="status-pill ${escapeHtml(status)}">${escapeHtml(statusLabel(status))}</span></td>
            <td>${escapeHtml(countText)}<br><span class="hint">${escapeHtml(secText)}</span></td>
            <td><div class="clip" title="${escapeHtml(linkText)}">${linkText ? highlightHistoryText(linkText, needle) : "-"}</div></td>
            <td><div class="clip" title="${escapeHtml(messageText)}">${messageText ? highlightHistoryText(messageText, needle) : "-"}</div></td>
          </tr>
        `;
      }).join("");
      body.querySelectorAll("tr.history-row").forEach((row) => {
        row.addEventListener("click", () => {
          selectedHistoryId = row.dataset.id || "";
          renderHistory();
        });
      });
    }
    function setHistoryStatusFilter(value) {
      historyStatusFilter = ["success", "failed"].includes(value) ? value : "all";
      document.querySelectorAll("[data-history-filter]").forEach((button) => {
        button.setAttribute("aria-pressed", button.dataset.historyFilter === historyStatusFilter ? "true" : "false");
      });
    }
    function clearHistoryFilters() {
      historyQuery = "";
      $("historySearch").value = "";
      setHistoryStatusFilter("all");
      renderHistory();
      $("historySearch").focus();
    }
    async function refreshHistory() {
      try {
        const data = await api("/api/history");
        historyItems = data.items || [];
        renderHistory();
      } catch (err) {
        $("historyBody").innerHTML = `<tr><td colspan="6"><div class="empty-state">${escapeHtml(err.message)}</div></td></tr>`;
      }
    }
    async function historyAction(path) {
      if (!selectedHistoryId) {
        alert("请先选择一条历史记录。");
        return;
      }
      await api(path, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ id: selectedHistoryId })
      });
    }
    async function exportDiagnostics(button) {
      const oldText = button ? button.textContent : "";
      if (button) { button.disabled = true; button.textContent = "正在导出…"; }
      try {
        const data = await api("/api/support/export", { method: "POST" });
        alert((data.message || "诊断报告已导出。") + "\n\n文件：" + (data.fileName || ""));
      } catch (err) {
        alert(err.message || "诊断报告导出失败，请重试。");
      } finally {
        if (button) { button.disabled = false; button.textContent = oldText; }
      }
    }
    async function copyPlainText(value) {
      const text = String(value || "");
      if (!text) throw new Error("没有生成可复制的诊断信息。");
      try {
        await navigator.clipboard.writeText(text);
        return;
      } catch (_) {}
      const area = document.createElement("textarea");
      area.value = text;
      area.setAttribute("readonly", "readonly");
      area.style.position = "fixed";
      area.style.opacity = "0";
      document.body.appendChild(area);
      area.select();
      let copied = false;
      try { copied = document.execCommand("copy"); }
      finally { area.remove(); }
      if (!copied) throw new Error("自动复制失败，请重试。");
    }
    function buildLocalSupportText(rawError) {
      const error = normalizedCustomerError(rawError, "操作没有完成。");
      const machine = ($("licenseMachineId") && $("licenseMachineId").textContent) || "未获取";
      const actions = error.actions.map((item, index) => (index + 1) + ". " + item);
      return [
        "风聆Studio 智能客服排障信息",
        "诊断协议：FL-SUPPORT-2-LOCAL",
        "版本：" + (runtimeInfo.appVersion || "未获取"),
        "芯片：" + (runtimeInfo.architectureLabel || "未获取"),
        "机器码：" + machine,
        "",
        "错误代码：" + error.errorCode,
        "发生阶段：" + error.stage,
        "问题说明：" + error.message,
        "是否可重试：" + (error.retryable ? "是" : "否"),
        error.networkDetail ? ("网络细分：" + error.networkDetail) : "",
        error.requestId ? ("请求编号：" + error.requestId) : "",
        error.supportId ? ("排障编号：" + error.supportId) : "",
        "建议操作：",
        ...actions,
        "",
        "请把这段文字完整发给风聆Studio 智能客服。",
        "不含卡密、Token、Cookie、邮箱、完整本机路径、渠道信息和内部处理参数。"
      ].filter(Boolean).join("\n") + "\n";
    }
    let lastCustomerError = null;
    async function runSupportSelfCheck(button, localError) {
      const oldText = button ? button.textContent : "";
      if (button) { button.disabled = true; button.textContent = "正在自检…"; }
      const status = $("selfCheckStatus");
      if (status) status.textContent = "正在检查登录、授权服务、Suno 网络、代理/VPN、磁盘和运行组件…";
      try {
        const data = await api("/api/support/self-check", { method: "POST" });
        await copyPlainText(data.supportText || "");
        if (status) status.textContent = "自检完成：" + (data.conclusion || "已生成排障信息") + "。诊断文字已复制，直接粘贴给智能客服即可。";
        const openBtn = $("openCustomerSupportBtn");
        if (openBtn) openBtn.classList.toggle("hidden", !data.supportAvailable);
        const licenseOpenBtn = $("licenseOpenSupportBtn");
        if (licenseOpenBtn) licenseOpenBtn.classList.toggle("hidden", !data.supportAvailable);
        if (button) button.textContent = "已复制，粘贴给客服即可";
        setTimeout(() => { if (button) button.textContent = oldText; }, 2200);
        return data;
      } catch (err) {
        const fallbackError = localError || lastCustomerError;
        if (fallbackError) {
          await copyPlainText(buildLocalSupportText(fallbackError));
          if (status) status.textContent = "本机自检服务暂时未响应，已复制当前问题；直接粘贴给智能客服即可。";
          if (button) button.textContent = "已复制当前问题";
          setTimeout(() => { if (button) button.textContent = oldText; }, 2200);
          return { ok: true, localFallback: true };
        }
        if (status) status.textContent = (err && err.message) || "自检失败，请直接导出完整诊断报告。";
        alert((err && err.message) || "自检失败，请直接导出完整诊断报告。");
        throw err;
      } finally {
        if (button) button.disabled = false;
        if (button && button.textContent === "正在自检…") button.textContent = oldText;
      }
    }
    // [2026-07-20] 版本徽标：唯一数据源是后端 APP_VERSION，经 /api/status 的
    // appVersion 字段下发，前端任何位置都不硬编码版本号；未来发版只改后端一处。
    // 红线：这里只渲染纯版本号，渠道/发布标识永不上界面。
    let versionRendered = false;
    let runtimeInfo = {};
    function architectureLabel(arch, hostPlatform) {
      const value = String(arch || "").toLowerCase();
      if (hostPlatform === "windows") return value ? "64 位" : "";
      if (value === "arm64" || value === "aarch64") return "Apple 芯片";
      if (value === "x86_64" || value === "amd64") return "Intel 芯片";
      return value ? "未知芯片" : "";
    }
    function applyVersion(v, arch, hostPlatform) {
      const ver = String(v || "").trim();
      if (!ver) return;
      const archText = architectureLabel(arch, hostPlatform);
      if (archText) runtimeInfo.architectureLabel = archText;
      runtimeInfo.appVersion = ver;
      if (versionRendered && !archText) return;
      versionRendered = true;
      const badge = $("versionBadge");
      if (badge) { badge.textContent = "v" + ver; badge.classList.remove("hidden"); }
      const licVer = $("licenseVersion");
      if (licVer) { licVer.textContent = "v" + ver + (archText ? (" · " + archText) : ""); }
      document.title = "风聆Studio v" + ver;
    }
    let statusRefreshInFlight = false;
    let localBackendRecoveryBusy = false;
    let appStarted = false;
    let activationBackendPoll = null;
    let activationBackendHealthInFlight = false;
    function showLocalBackendDisconnected() {
      setLogin(false, "本机后台断开", "请点“一键恢复”，无需清除 Suno 登录。");
      $("localBackendOffline").classList.remove("hidden");
      $("loginSunoBtn").disabled = true;
      $("clearBtn").classList.add("hidden");
    }
    async function localBackendAction(action) {
      if (localBackendRecoveryBusy) return;
      localBackendRecoveryBusy = true;
      $("localBackendRecoverBtn").disabled = true;
      $("localBackendExitBtn").disabled = true;
      try {
        const bridge = window.pywebview && window.pywebview.api;
        if (!bridge || typeof bridge[action] !== "function") throw new Error("请退出此窗口，从" + ((typeof navigator !== "undefined" && /Windows/i.test(navigator.userAgent || "")) ? "开始菜单或桌面图标" : "“应用程序”") + "重新打开风聆Studio。卡密与登录无需清除。");
        const result = await bridge[action]();
        $("localBackendOfflineText").textContent = result.message || (result.ok ? "正在重新打开，请稍候…" : "请稍后重试。");
      } catch (error) {
        $("localBackendOfflineText").textContent = error.message || ("自动恢复暂未完成，请从" + ((typeof navigator !== "undefined" && /Windows/i.test(navigator.userAgent || "")) ? "开始菜单或桌面图标" : "“应用程序”") + "重新打开风聆Studio。");
      } finally {
        localBackendRecoveryBusy = false;
        $("localBackendRecoverBtn").disabled = false;
        $("localBackendExitBtn").disabled = false;
      }
    }
    $("localBackendRecoverBtn").addEventListener("click", () => localBackendAction("restart_local_backend"));
    $("localBackendExitBtn").addEventListener("click", () => localBackendAction("exit_disconnected_window"));
    async function checkActivationBackendHealth() {
      // 未激活时只探测本机存活；不周期访问授权服务或 Suno。
      // 进入主页面后停止此定时器，由 refreshStatus 接管。
      if (appStarted || activationBackendHealthInFlight) return;
      activationBackendHealthInFlight = true;
      const controller = new AbortController();
      const timeout = setTimeout(() => controller.abort(), 6000);
      try {
        const runtime = await api("/api/runtime/identity", {signal: controller.signal});
        if (!runtime.ok || !runtime.appVersion) throw new Error("本机后台没有就绪");
        if (appStarted) return;
        runtimeInfo = {
          appVersion: String(runtime.appVersion || ""),
          architectureLabel: architectureLabel(runtime.arch, runtime.platform),
          osVersion: String(runtime.osVersion || "")
        };
        applyVersion(runtime.appVersion, runtime.arch, runtime.platform);
        const wasOffline = !$("localBackendOffline").classList.contains("hidden");
        $("localBackendOffline").classList.add("hidden");
        if (wasOffline) setLogin(false, "Suno 未连接");
      } catch (_) {
        if (!appStarted) showLocalBackendDisconnected();
      } finally {
        clearTimeout(timeout);
        activationBackendHealthInFlight = false;
      }
    }
    let statusFailureCount = 0;
    async function refreshStatus() {
      if (statusRefreshInFlight) return;
      statusRefreshInFlight = true;
      const controller = new AbortController();
      const timeout = setTimeout(() => controller.abort(), 6000);
      try {
        const data = await api("/api/status", {signal: controller.signal});
        statusFailureCount = 0;
        $("localBackendOffline").classList.add("hidden");
        applyVersion(data.appVersion);
        renderUpdateRecovery(data.updateRecovery);
        const helperInstallMode = String(data.browserHelperInstallMode || "");
        const installHelperBtn = $("installHelperBtn");
        if (installHelperBtn) {
          installHelperBtn.textContent = helperInstallMode === "store"
            ? "安装 Google 登录助手（Chrome 商店） ↗"
            : helperInstallMode === "bundled"
              ? "安装登录助手（内置版）"
              : "登录助手配置异常，请联系客服";
          installHelperBtn.disabled = helperInstallMode === "unavailable";
        }
        // [2026-07-19 体验修复] ④⑤⑥：登录状态显示账号标识；过期文案给出
        // 准确的默认浏览器指引；重新登录/扩展重发成功后这里会在下一次轮询
        // （≤5 秒）自动清掉旧的过期提示与红色状态点
        const acct = data.accountLabel ? ("（" + data.accountLabel + "）") : "";
        if (data.token && !data.accountVerified) {
          setLogin(
            false,
            "Suno 登录需重新连接",
            "检测到旧版登录状态，点“连接 Suno 账号”会先清掉它再重新连接。"
          );
        } else if (data.connectGuide && data.connectGuide.state === "account-mismatch") {
          // 浏览器端被拒原因此前只回给助手；现在直接告诉客户，不再空等到超时。
          setLogin(false, "浏览器里是另一个 Suno 账号", data.connectGuide.next || "");
        } else if (data.token && data.tokenLikelyExpired) {
          const br = data.resultBrowser ? ("已配对的 " + data.resultBrowser) :
            data.defaultBrowser ? ("你的默认浏览器（" + data.defaultBrowser + "）") : "你的默认浏览器";
          const detail = "Suno 登录可能已过期" + (data.tokenAgeMinutes ? ("（" + data.tokenAgeMinutes + " 分钟前同步）") : "")
            + "。" + (data.loginRefreshAvailable
              ? "点击“恢复 Suno 连接”，需要时软件会在" + br + "里打开 Suno 自动续上，无需重装助手或清除账号。"
              : "请点“连接 Suno 账号”，并在" + br + "重新连接。");
          setLogin(false, data.loginRefreshAvailable ? "Suno 登录待续期" : "Suno 登录需重新连接", detail);
          if (data.loginRefreshAvailable && !$("loginSunoBtn").__fenglingRefreshing) {
            $("loginSunoBtn").textContent = "恢复 Suno 连接";
          }
        } else if (!data.token && googleLoginActive && Date.now() < googleLoginWaitingUntil) {
          setLogin(false, "等待浏览器登录", "请在刚打开的 Suno 页面完成登录并保持页面打开，连接会自动同步。");
        } else if (!data.token && googleLoginActive && googleLoginWaitingUntil) {
          setLogin(false, "本次连接等待已超时", "点“旧页面已处理，重新开始连接”会换一张新的连接重新开始；旧页面不用管，也不用删除浏览器数据。");
        } else {
          setLogin(data.token && data.accountVerified, data.token ? ("Suno 已安全连接" + acct) : "Suno 未连接");
        }
        // 即使旧 token 已过期/不可验证，也必须给用户一个可见的
        // “清除旧连接”入口，否则切换账号时会被安全冲突拦住。
        if (data.token && !loginReady) {
          $("clearBtn").classList.remove("hidden");
          $("clearBtn").textContent = "清除旧连接";
        } else if (loginReady) {
          $("clearBtn").textContent = "断开 Suno 连接";
        }
        applyHelperCompatibility(data.helperCompatibility);
        if (!loginReady) {
          applyHelperStatus(data.browserHelper || {});
        } else if ($("helperState")) {
          // 已经安全连接后不再让旧助手的清理提示盖住成功状态。
          $("helperState").classList.add("hidden");
        }
        // 引导最后渲染：它要显示的按钮（如“打开扩展管理页”）不能被上面的旧逻辑再藏起来。
        if (typeof applyConnectGuide === "function") applyConnectGuide(data.connectGuide);
        // Google 登录后结果固定回到完成配对的 Chrome / Edge；邮箱登录或
        // 旧版登录态没有浏览器标记时，才跟随 macOS 默认浏览器。
        const bh = $("browserHint");
        if (bh) {
          const resultBrowser = data.resultBrowser || data.defaultBrowser || "";
          // 还没连接时不提“会用 Safari 打开”，免得和“请用 Chrome/Edge 登录”的引导互相打架。
          bh.textContent = resultBrowser && data.token
            ? ("上传完成和“打开结果”会使用 " + resultBrowser + " 打开；请确认该浏览器里登录的是同一个 Suno 账号。")
            : "";
        }
        if (data.job) {
          window.FenglingUploadSound?.observe(data.job);
          setRunning(data.job.running);
          applyProgress(data.job.logs || "", !!data.job.running, data.job.code, data.job.finalStatus || "", data.job.summary || {});
        }
      } catch (err) {
        statusFailureCount += 1;
        if (statusFailureCount >= 2) {
          showLocalBackendDisconnected();
        } else {
          setLogin(false, "正在重新检查连接", "本机状态暂未响应，登录信息和任务均已保留；请稍候，不需要重装或清除登录。");
        }
      } finally {
        clearTimeout(timeout);
        statusRefreshInFlight = false;
      }
    }
    // “连接 Suno”三步引导：完全由后台 /api/status 的只读结论渲染，不改任何登录状态。
    const CONNECT_STEP_IDS = Object.freeze({browser: "connectStepBrowser", helper: "connectStepHelper", account: "connectStepAccount"});
    const CONNECT_ACTION_TARGETS = Object.freeze({
      "install-helper": "installHelperBtn", "manage-extensions": "cleanupLegacyHelperBtn",
      "switch-account": "clearBtn", "refresh": "loginSunoBtn", "connect": "loginSunoBtn",
      "download-chrome": "getChromeBtn"
    });
    // 3.0.1：没检测到助手（或要删旧助手）时，要点的按钮在助手区；窗口小的时候它会被挤到
    // 登录卡下面看不见。这时把助手区整块挪到「连接 Suno 账号 / Google 登录」下面，其余时候放回原位。
    // 只移动节点，按钮和事件都不变。
    const HELPER_TOOL_ACTIONS = Object.freeze(["install-helper", "manage-extensions"]);
    function placeHelperTools(promote) {
      const tools = $("helperDetails");
      const anchor = $("loginChoicePanel");
      const home = $("browserHint");
      if (!tools || !anchor || !home || !anchor.parentNode || anchor.parentNode !== home.parentNode) return;
      tools.classList.toggle("helper-tools-promoted", !!promote);
      if (promote) {
        if (anchor.nextElementSibling !== tools) anchor.parentNode.insertBefore(tools, anchor.nextElementSibling);
      } else if (home.previousElementSibling !== tools) {
        home.parentNode.insertBefore(tools, home);
      }
    }
    function applyConnectGuide(guide) {
      const box = $("connectGuide");
      if (!box) return;
      Object.values(CONNECT_ACTION_TARGETS).forEach((id) => { const el = $(id); if (el) el.classList.remove("next-step-target"); });
      const tip = $("connectTip");
      guide = guide && typeof guide === "object" ? guide : null;
      const panel = box.parentElement;
      if (!guide) {
        placeHelperTools(false);
        box.classList.add("hidden");
        if (panel && panel.classList) panel.classList.remove("guide-active");
        if (tip) tip.classList.add("hidden");
        return;
      }
      (Array.isArray(guide.steps) ? guide.steps : []).forEach((step) => {
        const rowId = step && CONNECT_STEP_IDS[step.id];
        if (!rowId || !$(rowId)) return;
        $(rowId).dataset.state = ["done", "current", "warn", "todo"].includes(step.state) ? step.state : "todo";
        $(rowId + "Text").textContent = String(step.text || "");
      });
      const show = !guide.connected || guide.state === "connected-mismatch";
      box.classList.toggle("hidden", !show);
      placeHelperTools(show && HELPER_TOOL_ACTIONS.includes(guide.action));
      if (panel && panel.classList) panel.classList.toggle("guide-active", show);
      $("connectNext").textContent = String(guide.next || "");
      $("connectNext").classList.toggle("hidden", !guide.next);
      $("getChromeBtn").classList.toggle("hidden", guide.action !== "download-chrome");
      if (guide.action === "manage-extensions") showLegacyHelperCleanup(true);
      const target = $(CONNECT_ACTION_TARGETS[guide.action] || "");
      if (target && !target.disabled) target.classList.add("next-step-target");
      if (tip) {
        tip.textContent = String(guide.tip || "");
        tip.classList.toggle("hidden", !guide.tip);
      }
    }
    let jobPollFailures = 0;
    let jobPollInFlight = false;
    async function pollJob() {
      if (jobPollInFlight) return;
      jobPollInFlight = true;
      clearTimeout(pollTimer);
      const controller = new AbortController();
      const timeout = setTimeout(() => controller.abort(), 6000);
      try {
        const data = await api("/api/job", {signal: controller.signal});
        window.FenglingUploadSound?.observe(data);
        jobPollFailures = 0;
        setRunning(!!data.running);
        applyProgress(data.logs || "", !!data.running, data.code, data.finalStatus || "", data.summary || {});
        if (data.running) {
          pollTimer = setTimeout(pollJob, 900);
        } else {
          await refreshStatus();
          await refreshHistory();
        }
      } catch (err) {
        jobPollFailures += 1;
        showMsg("暂时无法读取上传进度，任务结果尚未确认。请勿重复上传，正在重新检查；已保存的登录和文件不会被清除。", true);
        // Keep the existing running guard: a failed read is not a failed job.
        // Only retry the read, never the upload POST. Status polling continues.
        if (jobPollFailures < 3) pollTimer = setTimeout(pollJob, 5000);
        else showLocalBackendDisconnected();
      } finally {
        clearTimeout(timeout);
        jobPollInFlight = false;
      }
    }
    $("uploadForm").addEventListener("submit", async (event) => {
      event.preventDefault();
      if (uploadStarting || jobRunning) return;
      if (rateLimitRemaining(rateLimitState, performance.now()) > 0) {
        renderRateLimit();
        showMsg("Suno 仍在限制请求，请等倒计时结束后再试，不要反复提交。", true);
        return;
      }
      const files = Array.from($("audio").files || []);
      if (!files.length) {
        showMsg("请先拖入或选择一个音频文件。", true);
        return;
      }
      const form = new FormData();
      const selectedMode = document.querySelector('input[name="uploadMode"]:checked');
      const uploadMode = selectedMode ? selectedMode.value : "fast";
      form.append("audio", files[0]);
      form.append("uploadMode", uploadMode);
      form.append("title", $("title").value || files[0].name.replace(/\.[^.]+$/, ""));
      form.append("render", "1");
      form.append("splitMode", "smart");
      form.append("targetSec", "5.4");
      form.append("maxSec", "5.5");
      form.append("searchSec", "1.0");
      form.append("remoteCutUrl", "");
      form.append("remoteFallback", "1");
      resetProgress();
      $("progressText").textContent = "正在检查音频、登录和电脑状态…";
      uploadStarting = true;
      syncUploadControls();
      try {
        await api("/api/upload/preflight", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ fileName: files[0].name, fileSize: files[0].size })
        });
        $("progressText").textContent = uploadMode === "perfect"
          ? "检查通过，正在开始完美上传…"
          : "检查通过，正在开始快速上传…";
        setRunning(true);
        const started = await api("/api/start", { method: "POST", body: form });
        // A confirmed start is not undone by an optional sound/history failure.
        // Keep the running guard and query the original task; never invite a repost.
        try { window.FenglingUploadSound?.submitted?.(started); } catch (_) {}
        try { await refreshHistory(); } catch (_) {}
        pollJob();
      } catch (err) {
        lastCustomerError = (err && err.customerError) || normalizedCustomerError(null, (err && err.message) || "上传失败，请稍后重试");
        const suffix = err && err.supportId ? ("（排障编号：" + err.supportId + "）") : "";
        showMsg((err && err.message ? err.message : "上传失败，请稍后重试") + suffix, true);
        renderCustomerError(
          $("errBox"),
          err && err.customerError,
          (err && err.message) || "上传失败，请稍后重试"
        );
        if (err && err.action === "connect-suno") {
          setLogin(false, "请先连接 Suno 账号");
        }
        $("copyDiagnosticBtn").classList.remove("hidden");
        $("exportDiagnosticBtn").classList.remove("hidden");
        setRunning(false);
        await refreshHistory();
      } finally {
        uploadStarting = false;
        syncUploadControls();
      }
    });
    $("stopBtn").addEventListener("click", async () => {
      try { await api("/api/stop", { method: "POST" }); } catch (_) {}
      await refreshStatus();
    });
    $("openResultBtn").addEventListener("click", async () => {
      try { await api("/api/open-result", { method: "POST" }); } catch (err) { alert(err.message); }
    });
    $("historyRefreshBtn").addEventListener("click", refreshHistory);
    $("historySearch").addEventListener("input", (event) => {
      historyQuery = String(event.target.value || "");
      renderHistory();
    });
    $("historySearch").addEventListener("keydown", (event) => {
      if (event.key === "Escape" && historyQuery) { event.preventDefault(); clearHistoryFilters(); }
    });
    document.querySelectorAll("[data-history-filter]").forEach((button) => {
      button.addEventListener("click", () => {
        setHistoryStatusFilter(button.dataset.historyFilter);
        renderHistory();
      });
    });
    $("historyOpenUrlBtn").addEventListener("click", async () => {
      try { await historyAction("/api/history-open-url"); } catch (err) { alert(err.message); }
    });
    $("historyRecoverBtn").addEventListener("click", async function () {
      const oldText = this.textContent;
      this.disabled = true;
      this.textContent = "正在恢复…";
      try {
        if (!selectedHistoryId) throw new Error("请先选择一条历史记录。");
        const data = await api("/api/history-recover-result", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ id: selectedHistoryId })
        });
        alert(data.message || "云端歌曲记录已恢复。");
        await refreshHistory();
      } catch (err) {
        alert((err && err.message) || "未能恢复，请导出诊断报告。");
      } finally {
        this.disabled = false;
        this.textContent = oldText;
      }
    });
    $("historyOpenFolderBtn").addEventListener("click", async () => {
      try { await historyAction("/api/history-open-folder"); } catch (err) { alert(err.message); }
    });
    $("historyClearFailedBtn").addEventListener("click", async () => {
      if (!confirm("确认清除失败/中断的上传历史？成功记录会保留。")) return;
      try {
        const data = await api("/api/history-clear-failed", { method: "POST" });
        selectedHistoryId = "";
        await refreshHistory();
        $("historySummary").textContent = `已清除 ${data.removed || 0} 条失败/中断历史。`;
      } catch (err) {
        alert(err.message);
      }
    });
    $("copyDiagnosticBtn").addEventListener("click", function () { runSupportSelfCheck(this, lastCustomerError).catch(() => {}); });
    $("rateLimitCopyBtn").addEventListener("click", function () {
      runSupportSelfCheck(this, {
        errorCode: "SERVICE_BUSY", stage: "Suno 请求等待",
        message: "Suno 暂时限制请求，请按页面倒计时等待，不要反复提交。",
        supportId: rateLimitState ? rateLimitState.supportId : "",
      }).catch(() => {});
    });
    $("selfCheckBtn").addEventListener("click", function () { runSupportSelfCheck(this).catch(() => {}); });
    $("historySelfCheckBtn").addEventListener("click", function () { runSupportSelfCheck(this).catch(() => {}); });
    $("supportFaqBtn").addEventListener("click", openSupportFaq);
    $("historyFaqBtn").addEventListener("click", openSupportFaq);
    $("licenseFaqBtn").addEventListener("click", openSupportFaq);
    $("supportFaqCloseBtn").addEventListener("click", closeSupportFaq);
    $("supportFaqModal").addEventListener("click", (event) => {
      if (event.target === $("supportFaqModal")) closeSupportFaq();
    });
    document.addEventListener("keydown", (event) => {
      const modal = $("supportFaqModal");
      if (modal.classList.contains("hidden")) return;
      if (event.key === "Escape") {
        closeSupportFaq();
        return;
      }
      if (event.key !== "Tab") return;
      const focusable = Array.from(modal.querySelectorAll(
        'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
      )).filter((element) => element.offsetParent !== null);
      if (!focusable.length) {
        event.preventDefault();
        return;
      }
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      if (event.shiftKey && (document.activeElement === first || !modal.contains(document.activeElement))) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && (document.activeElement === last || !modal.contains(document.activeElement))) {
        event.preventDefault();
        first.focus();
      }
    });
    $("exportDiagnosticBtn").addEventListener("click", function () { exportDiagnostics(this); });
    $("sideExportDiagnosticBtn").addEventListener("click", function () { exportDiagnostics(this); });
    $("historyExportDiagnosticBtn").addEventListener("click", function () { exportDiagnostics(this); });
    $("openCustomerSupportBtn").addEventListener("click", async function () {
      try { await api("/api/support/open", { method: "POST" }); }
      catch (err) { alert(err.message || "暂时无法打开智能客服。"); }
    });
    $("licenseOpenSupportBtn").addEventListener("click", async function () {
      try { await api("/api/support/open", { method: "POST" }); }
      catch (err) { alert(err.message || "暂时无法打开智能客服。"); }
    });
    $("loginSunoBtn").addEventListener("click", async () => {
      const button = $("loginSunoBtn");
      if (button.__fenglingRefreshing) return;
      // 若已有有效登录态（内置登录，或浏览器插件刚发过），直接显示已连接、不重复弹内置窗
      try {
        const s = await api("/api/status");
        if (s.token && s.accountVerified && !s.tokenLikelyExpired) {
          setLogin(true, "Suno 已安全连接" + (s.accountLabel ? ("（" + s.accountLabel + "）") : ""));
          return;
        }
        if (s.token && !s.accountVerified && !button.__fenglingLegacyClearing) {
          // 旧版本留下的登录状态无法用于上传，也会挡住新的连接。客户点“连接”就是要重连：
          // 确认后替他清掉旧状态（卡密、历史、歌曲都不受影响），再进入登录方式选择。
          if (!confirm("检测到旧版本留下的 Suno 登录状态，需要清掉后重新连接一次。\n\n卡密、上传历史和歌曲都不受影响；之前的浏览器连接也会一起清掉，稍后重新连接即可。继续？")) return;
          button.__fenglingLegacyClearing = true;
          try {
            await api("/api/clear-token", { method: "POST" });
            $("loginGuide").textContent = "已清掉旧版本留下的登录状态，请选择登录方式重新连接。";
          } catch (error) {
            $("loginGuide").textContent = (error && error.message) || "旧登录状态暂时没能清除，请先点“清除旧连接”。";
            return;
          } finally {
            button.__fenglingLegacyClearing = false;
          }
          try { await refreshStatus(); } catch (_) {}
          $("loginChoicePanel").classList.remove("hidden");
          return;
        }
        if (s.token && s.accountVerified && s.tokenLikelyExpired && s.loginRefreshAvailable) {
          if (button.__fenglingRefreshing) return;
          button.__fenglingRefreshing = true;
          setLogin(false, "正在恢复 Suno 连接", "需要时软件会在已连接的浏览器里打开 Suno，最多等约 40 秒；不需要重新安装助手。");
          $("loginGuide").textContent = "正在恢复 Suno 连接：需要时会在已连接的浏览器里打开 Suno 页面，请稍候，最多约 40 秒。";
          try {
            const result = await api("/api/refresh-token", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ openBrowser: true })
            });
            if (!result.ok) throw new Error(result.message || "尚未恢复连接，请在已配对的浏览器中打开 Suno 后再试。");
            const fresh = await api("/api/status");
            if (!fresh.token || !fresh.accountVerified || fresh.tokenLikelyExpired) {
              throw new Error("尚未确认新的 Suno 登录状态，请保持官网页面打开后再试。");
            }
            setLogin(true, "Suno 已安全连接" + (fresh.accountLabel ? ("（" + fresh.accountLabel + "）") : ""));
          } catch (error) {
            setLogin(false, "Suno 连接尚未恢复", error.message);
            $("loginGuide").textContent = error.message;
            $("loginChoicePanel").classList.remove("hidden");
          } finally {
            button.__fenglingRefreshing = false;
            button.disabled = loginReady;
            button.textContent = loginReady ? "Suno 已连接" : "恢复 Suno 连接";
          }
          return;
        }
      } catch (_) {}
      const panel = $("loginChoicePanel");
      panel.classList.toggle("hidden");
      if (!panel.classList.contains("hidden")) {
        $("loginGuide").textContent = "请选择一种登录方式。大多数用户直接点 Google 登录即可。";
      }
    });
    $("emailLoginBtn").addEventListener("click", async () => {
      const btn = $("emailLoginBtn");
      googleLoginActive = false;
      googleLoginWaitingUntil = 0;
      $("googleLoginBtn").__fenglingLoginAttempt = null;
      $("googleLoginBtn").disabled = false;
      $("restartGoogleLoginBtn").classList.add("hidden");
      $("helperState").classList.add("hidden");
      // 内置登录靠 pywebview 桥；在普通浏览器里打开时没有该桥
      if (!(window.pywebview && window.pywebview.api && window.pywebview.api.open_suno_login)) {
        setLogin(false, "请在风聆Studio App 内点登录");
        return;
      }
      btn.disabled = true;
      setLogin(false, "登录窗口已打开，请在窗口里用邮箱登录…");
      try {
        const res = await window.pywebview.api.open_suno_login();
        if (res && res.ok) {
          setLogin(true, "Suno 已安全连接");
        } else {
          setLogin(false, (res && res.message) || "尚未完成登录，请再点一次“连接 Suno 账号”");
        }
      } catch (e) {
        setLogin(false, "登录失败，请重试");
      }
      await refreshStatus();
      btn.disabled = false;
    });
    $("googleLoginBtn").addEventListener("click", async () => {
      if (!(window.pywebview && window.pywebview.api && window.pywebview.api.open_browser_login)) {
        setLogin(false, "请在风聆Studio App 内完成连接");
        return;
      }
      const btn = $("googleLoginBtn");
      if (btn.__fenglingLoginAttempt) return;
      const attempt = {};
      btn.__fenglingLoginAttempt = attempt;
      const isCurrent = () => btn.__fenglingLoginAttempt === attempt && googleLoginActive;
      const restart = btn.dataset.restartConnection === "true";
      delete btn.dataset.restartConnection;
      // “已安装，继续连接”：助手若还没带着本次票据报到，软件会用同一张票补开一个新页面。
      const reopen = btn.dataset.reopenConnection === "true";
      delete btn.dataset.reopenConnection;
      googleLoginActive = true;
      googleLoginWaitingUntil = Date.now() + 5 * 60 * 1000;
      btn.disabled = true;
      setLogin(false, "正在打开浏览器…");
      setHelperState("", "正在检测 Google 登录助手…");
      try {
        const res = restart ? await window.pywebview.api.open_browser_login(true)
          : reopen ? await window.pywebview.api.open_browser_login(false, true)
          : await window.pywebview.api.open_browser_login();
        if (!isCurrent()) return;
        if (!res || !res.ok) throw new Error((res && res.message) || "无法打开浏览器");
        const expiresAt = Number(res.expiresAt);
        googleLoginWaitingUntil = expiresAt > 0 ? expiresAt * 1000 : Date.now() + Math.max(0, Number(res.expiresIn == null ? 300 : res.expiresIn)) * 1000;
        $("restartGoogleLoginBtn").classList.remove("hidden");
        $("loginGuide").textContent = "重复点击会继续本次连接，不会延长有效期。连接页被关掉了或一直没反应，点“旧页面已处理，重新开始连接”换一张新的连接；软件不会自动关闭浏览器或删除数据。";
        const browserName = res.defaultBrowser ? ("（" + res.defaultBrowser + "）") : "";
        setLogin(false, res.browserOpened === false ? "本次连接仍有效，请回到刚才的 Suno 页面继续登录；不会重复打开页面。" : "请在刚打开的浏览器" + browserName + "里完成 Google 登录。");
        const initialMigrationHint = String(res.migrationHint || "");
        if (initialMigrationHint) {
          setHelperState("warn", initialMigrationHint);
          showLegacyHelperCleanup(true);
        }
        // 最多等 12 秒确认助手是否存在；不再让客户面对 90 秒无意义等待。
        // 2.8.1：Chrome 冷启动、国内网络打开 suno.com 首屏常超过 5 秒，原来 5 秒就判
        // 「没检测到助手」会误报。前 5 秒照旧读满（以最后一次为准，过时的配对不会留下
        // 已连接）；5 秒时还没检测到助手，才继续等，最长 12 秒，检测到就停。
        // 助手已连接但用户仍在登录时，页面自己的 5 秒状态轮询会继续接收最终结果。
        let helperDetected = false;
        let helperPaired = false;
        let storeHelperDetected = false;
        let migrationSeen = !!initialMigrationHint;
        for (let i = 0; i < 24; i += 1) {
          if (i >= 10 && helperDetected) break;
          if (i === 10) setHelperState("warn", "正在等浏览器打开 Suno 并检测登录助手……");
          await new Promise((resolve) => setTimeout(resolve, 500));
          if (!isCurrent()) return;
          try {
            const status = await loginStatusRead();
            if (!isCurrent()) return;
            // 成功登录永远优先于旧助手的提示快照。商店助手已经完成安全配对时，
            // 另一个失效的旧助手只应作为清理提醒，不能把成功改判成失败。
            if (status.token && status.accountVerified && !status.tokenLikelyExpired) {
              setLogin(true, "Suno 已安全连接" + (status.accountLabel ? ("（" + status.accountLabel + "）") : ""));
              return;
            }
            const helper = status.browserHelper || {};
            helperPaired = !!(helper.detected && helper.compatible && helper.currentPairing);
            if (helper.detected) {
              helperDetected = true;
              storeHelperDetected = storeHelperDetected || !!helper.storeInstalled;
              applyHelperStatus(helper);
              const migrationMessage = helperMigrationMessage(helper);
              if (migrationMessage) {
                migrationSeen = true;
                setHelperState("warn", migrationMessage);
              }
              if (!helper.compatible) {
                migrationSeen = true;
                setHelperState("warn", "检测到旧版助手；它无法完成连接，请安装商店最新版。");
              }
              if (helper.currentPairing) {
                setLogin(false, "登录助手已连接，等待你在 Suno 完成 Google 登录。");
              }
            }
          } catch (_) {
            if (!isCurrent()) return;
            setHelperState("warn", "软件后台暂未响应，无法判断助手是否已连接；请稍后重新检测，无需重装助手。");
            setLogin(false, "连接状态暂未确认");
            return;
          }
        }
        if (!isCurrent()) return;
        if (migrationSeen && !storeHelperDetected) {
          setHelperState("warn", "当前检测到的是旧助手，无法完成安全连接");
          showLegacyHelperCleanup(true);
          setLogin(false, "需要换成商店版登录助手", "请先安装商店版，再点“打开扩展管理页，删除旧助手”。");
          $("loginGuide").textContent = "请先点“安装 Google 登录助手（Chrome 商店）”装商店版，再点“打开扩展管理页，删除旧助手”，然后重新点“Google 登录”。";
        } else if (helperPaired) {
          setHelperState("ok", "登录助手已连接，请继续在浏览器完成 Google 登录");
          setLogin(false, "等你在浏览器里登录", "请继续在浏览器完成 Google 登录；完成后软件会自动确认。");
          $("loginGuide").textContent = "请在刚打开的 Suno 页面登录你的账号，登录后这里会自动显示已连接。";
        } else if (helperDetected) {
          setHelperState("warn", "检测到助手，但尚未连接本次登录；这不等于 Suno 已连接。");
          setLogin(false, "助手还没连上本次登录", "请确认使用了已安装助手的浏览器个人资料。");
          $("loginGuide").textContent = "常见原因：助手装在 Chrome 的另一个用户里。请到装了助手的那个 Chrome 用户窗口里登录 Suno；或稍等几秒再点一次“Google 登录”，软件会重新打开连接页。无需重装风聆或删除浏览器数据。";
        } else {
          setHelperState("warn", "还没检测到登录助手");
          setLogin(false, "还没检测到 Google 登录助手", "没有检测到新版 Google 登录助手；如果已安装旧版，请先更新。");
          $("loginGuide").textContent = "第一次用 Google 登录，要先装一次登录助手：点下面“安装 Google 登录助手（Chrome 商店）”，装好后点“已安装，继续连接 Suno”。已经装过的，浏览器刚启动时可能要等几秒，这里会自动更新。";
          $("continueHelperLoginBtn").classList.remove("hidden");
        }
      } catch (err) {
        if (!isCurrent()) return;
        googleLoginWaitingUntil = 0;
        $("restartGoogleLoginBtn").classList.remove("hidden");
        const fullMessage = err.message || "Google 登录连接失败，请重试";
        // 顶部状态栏为了不挤压界面会省略长文字；登录区必须同时展示完整原因。
        setLogin(false, "Google 登录连接失败", fullMessage);
        $("loginGuide").textContent = fullMessage;
      } finally {
        if (btn.__fenglingLoginAttempt === attempt) {
          btn.__fenglingLoginAttempt = null;
          btn.disabled = false;
        }
      }
    });
    $("restartGoogleLoginBtn").addEventListener("click", () => {
      const btn = $("googleLoginBtn");
      if (btn.disabled || loginReady) return;
      if (!confirm("请先保存浏览器中的工作，手动关闭之前用于连接的 Suno 页面；其他浏览器个人资料里的旧连接页也可能干扰。\n\n确认已处理旧页面后，将作废旧的未完成连接并重新开始。软件不会自动关闭 Chrome、退出账号或删除任何浏览器数据。")) return;
      btn.dataset.restartConnection = "true";
      btn.click();
    });
    // [2026-07-19 体验修复] ⑨：本地临时文件一键清理（只删上传过程临时文件）
    async function refreshLocalTempInfo() {
      const el = $("localTempStatus");
      if (!el) return;
      try {
        const data = await api("/api/local-temp-info");
        if (!data.bytes) {
          el.textContent = "没有可清理的临时文件。只删除上传过程的临时文件，不影响已完成歌曲、历史记录、卡密和登录。";
        } else {
          el.textContent = "可释放空间：" + (data.human || "?") + "。只删除上传过程的临时文件，不影响已完成歌曲、历史记录、卡密和登录。";
        }
      } catch (err) {
        el.textContent = "临时文件统计暂不可用。";
      }
    }
    $("localTempCleanBtn").addEventListener("click", async () => {
      let info = null;
      try { info = await api("/api/local-temp-info"); } catch (_) {}
      const sizeText = info && info.human ? info.human : "这些";
      if (!confirm("确认清理 " + sizeText + " 临时文件？\n\n只删除上传过程的临时文件：已完成的歌曲、历史记录、卡密和登录状态都不受影响。")) return;
      $("localTempStatus").textContent = "正在清理临时文件…";
      try {
        const data = await api("/api/local-temp-clean", { method: "POST" });
        $("localTempStatus").textContent = "清理完成，已释放 " + (data.human || "?") + "。已完成歌曲、历史记录、卡密和登录均未受影响。";
      } catch (err) {
        $("localTempStatus").textContent = err.message;
      }
      await refreshLocalTempInfo();
    });
    // [2026-07-20 清理升级] 扫描结果逐条展示 标题/时长/日期/来源，删除前可核对；
    // 疑似但证据不足的进"需人工确认"桶，自动清理绝不动；成功歌曲相关素材自动保护。
    function fmtClipDuration(sec) {
      if (sec === null || sec === undefined || isNaN(Number(sec))) return "时长未知";
      const v = Number(sec);
      if (v < 60) return v.toFixed(1) + " 秒";
      return Math.floor(v / 60) + " 分 " + Math.round(v % 60) + " 秒";
    }
    function escHtml(s) {
      return String(s || "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
    }
    function renderCleanupList(data) {
      const box = $("cleanupList");
      if (!box) return;
      const clips = (data && data.clips) || [];
      if (!clips.length) { box.innerHTML = ""; return; }
      let html = "<ol style='margin:4px 0;padding-left:22px'>";
      clips.slice(0, 1000).forEach((c) => {
        const src = c.source === "studio-workspace" ? "Studio Workspace" : "作品库";
        const date = (c.createdAt || "").replace("T", " ") || "日期未知";
        html += `<li>${escHtml(c.title || c.fileName)} ｜ ${fmtClipDuration(c.durationSec)} ｜ ${escHtml(date)} ｜ ${src}</li>`;
      });
      if (clips.length > 1000) html += `<li>…以及另外 ${clips.length - 1000} 条</li>`;
      html += "</ol>";
      box.innerHTML = html;
    }
    function cleanupScanSummary(data) {
      const stats = data.scanStats || {};
      const limitReached = stats.scanLimitReached === true || stats.batchLimitReached === true;
      const inspected = Number.isFinite(Number(stats.recordsInspected)) ? Number(stats.recordsInspected) : Number(stats.clipsInspected || 0) + Number(stats.lookupAttempted || 0);
      const skippedKnown = Math.max(0, Number(stats.clipsSkippedKnown) || 0);
      // 权威信号：后端只在定位阶段找不到锚点、必须从头跳过已知记录时置
      // feedRepositioned=true。旧写法用 feedStopReason==="page_limit" 启发式推导，
      // 会把“整页都是已知记录且刚好停在分页预算”的普通重扫误报成重新定位。
      // 两个早退分支不带该键，所以必须 === true，不能用真值判断。
      // feedRepositioned 只能证明“本轮重新定位过”，不能替代“本轮干净地跑完分页
      // 预算”这个前提：该键一旦在定位阶段置真就不随中止回落，所以限流 / 登录失效 /
      // 403 / 取消 / 账号变更打断的半截结果也会四项全中。必须另外要求没有中止原因
      // （scanAbortReason 只在 complete/page_limit/batch_limit 时才是空串，见
      // dev_backend.py:3882-3884），否则被打断的一轮会被说成正常定位轮，还会连带
      // 抑制末尾“复制排障信息给客服”这条唯一的升级出口。
      const locatingOnly = !inspected && skippedKnown > 0 && stats.scanComplete === false
        && stats.feedRepositioned === true && !stats.scanAbortReason;
      const heading = locatingOnly ? "本次用于重新定位，定位进度已保存" : stats.scanComplete === true ? "本轮范围扫描完成" : limitReached ? "已到本次1000条检查上限，扫描已停止" : (stats.scanComplete === false ? "扫描未完成，进度已保留" : "扫描完整性未知，以下仅为已记录结果");
      let text = `${heading}：本次新检查 ${inspected} / 1000 条，待清理 ${data.total || 0} 条15秒及以下短记录（包含之前保留的名单）`;
      if (data.cumulativeInspected !== undefined) text += `；本轮累计检查 ${data.cumulativeInspected} 条`;
      if (stats.clipsInspected) text += `；已检查作品库 ${stats.clipsInspected} 条记录`;
      if (skippedKnown) text += `；已跳过 ${skippedKnown} 条检查过的记录，不重复计入本次1000条`;
      if (locatingOnly) text += "；列表发生过变化，本次尚未到达未检查区域，这不是没有碎片或扫描结束。点击“继续扫描下一轮”将从已保存位置继续，不要从头扫描";
      if (stats.lookupAttempted) text += `；已尝试核验历史记录 ${stats.lookupAttempted} 条`;
      if (data.reviewTotal) text += `；另有 ${data.reviewTotal} 条证据不足、需人工确认，不会自动清理`;
      if (data.protectedCount) text += `；${data.protectedCount} 条属于已成功歌曲，已自动保护`;
      if (stats.feedStopReason === "page_limit") text += "；作品库记录较多，本次仅检查了部分记录，不能据此确认旧素材已全部找齐";
      if (stats.feedStopReason === "invalid_response") text += "；作品库返回的数据不完整，暂时无法确认是否还有其他临时记录";
      if (stats.feedStopReason === "request_failed") text += "；读取作品库中途失败，暂时无法确认是否还有其他临时记录";
      if (stats.lookupFailed) text += `；有 ${stats.lookupFailed} 条历史记录未完成核验`;
      if (stats.lookupSkipped) text += `；另有 ${stats.lookupSkipped} 条历史记录尚未查询`;
      const abortMessages = {
        rate_limited: "Suno 暂时限制了请求，已停止后续查询；恢复时间尚未确认，请不要反复点击扫描或清理，稍后只重试一次",
        login_expired: "Suno 登录已失效，已停止后续查询；请重新连接同一个 Suno 账号后再扫描",
        access_denied: "Suno 拒绝了扫描请求（403），已停止后续查询；原因尚未确认，请检查 Suno 网页是否可用，仍失败时复制排障信息给客服"
      };
      if (Object.prototype.hasOwnProperty.call(abortMessages, stats.scanAbortReason)) text += "；" + abortMessages[stats.scanAbortReason];
      else if (stats.scanAbortReason === "candidate_limit") text += "；待清理名单已达1000条，请先处理本批名单，再继续扫描";
      else if (limitReached && stats.scanComplete !== true) text += "；进度已保存，再点扫描将继续下一轮，不会重复计入已检查的歌曲";
      else if (stats.scanComplete !== true && !locatingOnly) text += "；可先核对已列出的结果，再重新扫描；持续不完整时请复制排障信息给客服";
      if (data.jobRunning) text += `。注意：当前有上传任务在跑，完成前不能执行清理`;
      return text + "。短歌曲也可能在名单内；请核对标题和时长后确认，每小批最多20条，批间等待10秒，不会自动发起删除。新增歌曲可从头重新扫描。";
    }
    let cleanupScanId = "", cleanupPollTimer = null, cleanupBusy = false, cleanupLastResult = {}, cleanupGeneration = 0;
    const cleanupStages = {locating: "核对上次扫描位置", "scanning-library": "扫描作品库", "scanning-history": "核验历史记录",
      verifying: "删除前核验", cleaning: "移入回收站", "checking-results": "核对清理结果", "batch-wait": "批间保护等待", finished: "处理结束"};
    function cleanupButtons(busy) {
      cleanupBusy = busy;
      $("cleanupScanBtn").disabled = busy;
      $("cleanupResetBtn").disabled = busy;
      $("cleanupDeleteBtn").disabled = busy || !cleanupScanId;
      $("cleanupCancelBtn").disabled = !busy;
    }
    function showCleanupResult(data, mode) {
      cleanupLastResult = data;
      cleanupScanId = data.scanId || "";
      const status = $("cleanupStatus");
      if (mode === "scan") {
        if ((data.scanStats || {}).scanComplete === false) $("cleanupScanBtn").textContent = "继续扫描下一轮（最多1000条）";
        status.className = "cleanup-result" + ((data.scanStats || {}).scanAbortReason ? " warning" : "");
        status.textContent = cleanupScanSummary(data) + (data.coverageNotice || "");
        renderCleanupList(data);
        if (data.reviewTotal) $("cleanupList").insertAdjacentHTML("beforeend",
          "<p>以下证据不足，不会自动清理：</p><ul>" + (data.reviewClips || []).map(c =>
          "<li>" + escHtml(c.title || c.fileName) + " ｜ " + fmtClipDuration(c.durationSec) + "</li>").join("") + "</ul>");
      } else {
        const deleted = Number(data.deleted || 0), failed = Number(data.failed || 0);
        const skipped = Number(data.protectedSkipped || 0), total = Number(data.total || deleted + failed + skipped);
        const succeeded = total > 0 && deleted === total && data.cleanupOk === true && !failed && !skipped;
        const headline = succeeded ? "清理成功" : deleted > 0 ? "部分清理成功" : "本次没有确认清理成功的记录";
        status.className = "cleanup-result " + (succeeded ? "success" : "warning");
        status.textContent = headline + "：已确认清理 " + deleted + " / " + total + " 条。\n" +
          "待核对或重试 " + failed + " 条；安全跳过 " + skipped + " 条（未删除）。\n" +
          (data.message || "") + (succeeded ? " 可点击“继续扫描下一轮”向后检查，不会自动发起下一轮扫描或删除。" :
          "未确认的记录不计入成功；请查看停止原因，不要连续点击清理。");
        if (deleted) $("cleanupScanBtn").textContent = "继续扫描下一轮（最多1000条）";
        renderCleanupList({clips: data.remainingClips || []});
      }
      if (data.retryAfterSeconds > 0) $("cleanupStatus").textContent +=
        " 限流保护：至少等待 " + Math.ceil(data.retryAfterSeconds) + " 秒，再尝试一次（不保证届时恢复）。";
      if (!(mode === "scan" ? data.total : data.failed)) cleanupScanId = "";
      const batchCount = Number(mode === "scan" ? data.total : data.failed) || 0;
      if (batchCount > 1000) {
        cleanupScanId = "";
        status.className = "cleanup-result warning";
        status.textContent = "本次名单超过1000条，请重新扫描；为安全起见未开始清理。";
      }
      $("cleanupDeleteBtn").textContent = batchCount && batchCount <= 1000 ? `分批清理 ${batchCount} 条（每批20条）` : "确认清理本批记录";
      cleanupButtons(false);
    }
    async function pollCleanup(generation = cleanupGeneration) {
      try {
        const state = await api("/api/cleanup-status", {method: "POST"});
        if (generation !== cleanupGeneration) return;
        if (state.running) {
          cleanupButtons(true);
          $("cleanupStatus").className = "cleanup-result working";
          const p = state.progress || {};
          $("cleanupStatus").textContent = state.message || ((state.stopping ? "正在停止，等待当前请求结束…" : (cleanupStages[p.stage] || "正在准备")) +
            (p.total ? " " + (p.current || 0) + "/" + p.total : (p.current ? "，已检查 " + p.current + " 条" : "")));
          if (p.batches) $("cleanupStatus").textContent += `；第 ${p.batch} / ${p.batches} 小批，已确认清理 ${p.deleted || 0} 条`;
          if (p.waitSeconds) $("cleanupStatus").textContent += `；还有 ${p.waitSeconds} 秒。正在慢速保护处理，无需反复点击，可随时停止。`;
          cleanupPollTimer = setTimeout(() => pollCleanup(generation), 900);
        } else if (state.result && state.result.scanId) showCleanupResult(state.result, state.mode);
        else {
          cleanupButtons(false);
          if (state.message) {
            cleanupScanId = ""; cleanupButtons(false);
            $("cleanupStatus").textContent = state.message;
            $("cleanupStatus").className = "cleanup-result warning";
            renderCleanupList({clips: []});
          }
        }
      } catch (_) {
        if (generation !== cleanupGeneration) return;
        $("cleanupStatus").textContent = "暂时无法读取清理进度，请勿重复提交；恢复连接后重新查看结果。";
        $("cleanupStatus").className = "cleanup-result warning";
        if (cleanupBusy) cleanupPollTimer = setTimeout(() => pollCleanup(generation), 2000);
      }
    }
    async function doCleanup(mode, reset = false) {
      if (cleanupBusy) return;
      const count = Number(cleanupLastResult.remainingClips ? cleanupLastResult.failed : cleanupLastResult.total) || 0;
      if (mode === "delete" && (!cleanupScanId || count < 1 || count > 1000)) return;
      if (mode === "delete" && !confirm(`确认将名单中的 ${count} 条15秒及以下短记录移入Suno回收站？可能包含您主动制作的短歌曲，请先核对。将分 ${Math.ceil(count / 20)} 小批，每批最多20条，批间等待10秒，逐批核对成功数量。可随时停止；遇限流或结果未确认会停止，不盲目重删。不清空回收站；本地歌曲、下载文件、卡密与上传历史保留。`)) return;
      if (reset && !confirm("从头重新扫描会重置本轮扫描进度和待清理名单，不会删除任何歌曲。是否从头开始？")) return;
      const scanId = cleanupScanId;
      const generation = ++cleanupGeneration;
      cleanupScanId = ""; cleanupButtons(true);
      $("cleanupStatus").textContent = "正在准备…";
      $("cleanupStatus").className = "cleanup-result working";
      if (mode === "scan") renderCleanupList({clips: []});
      cleanupPollTimer = setTimeout(() => pollCleanup(generation), 900);
      try {
        const data = await api(mode === "scan" ? "/api/cleanup-scan" : "/api/cleanup-delete",
          {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({scanId, reset})});
        clearTimeout(cleanupPollTimer); showCleanupResult(data, mode);
      } catch (err) {
        clearTimeout(cleanupPollTimer);
        cleanupLastResult = {supportId: err.supportId, stopReason: "request_failed"};
        $("cleanupStatus").textContent = err.message; cleanupButtons(false);
        $("cleanupStatus").className = "cleanup-result warning";
        await pollCleanup(generation);
      }
    }
    $("cleanupScanBtn").addEventListener("click", () => doCleanup("scan"));
    $("cleanupResetBtn").addEventListener("click", () => doCleanup("scan", true));
    $("cleanupDeleteBtn").addEventListener("click", () => doCleanup("delete"));
    $("cleanupCancelBtn").addEventListener("click", async () => {
      try { await api("/api/cleanup-cancel", {method: "POST"}); } catch (_) {}
      $("cleanupStatus").textContent = "正在停止后续操作；已完成的清理不会撤回。";
    });
    $("cleanupSupportBtn").addEventListener("click", async () => {
      const d = cleanupLastResult, s = d.scanStats || {};
      await copyPlainText(["风聆Studio 清理排障信息", "版本：" + (d.appVersion || "5.0.3") + " · " + (d.editionMarker || ""),
        "请求编号：" + (d.supportId || "未取得"), "停止原因：" + (d.stopReason || s.scanAbortReason || "未记录"),
        "可清理：" + (d.total || 0), "已核验清理：" + (d.deleted || 0), "未确认：" + (d.failed || 0),
        "扫描完整：" + (s.scanComplete === true ? "已完成当前范围" : "未确认"),
        "扫描范围：作品库及本机历史证据，不代表所有 Workspace。"].join("\n"));
    });
    cleanupButtons(false);
    pollCleanup();
    $("lyricsConvertBtn").addEventListener("click", async () => {
      const lyrics = $("lyricsInput").value || "";
      const curMode = $("lyricsMode").value || "mandarin_pinyin";
      if (!lyrics.trim() && curMode !== "fetch_lyrics") {
        $("lyricsOutput").value = "请先粘贴歌词。";
        return;
      }
      $("lyricsOutput").value = "处理中...";
      try {
        const data = await api("/api/lyrics-convert", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ mode: curMode, lyrics })
        });
        $("lyricsOutput").value = data.result || "";
        if (data.notice) alert(data.notice);
      } catch (err) {
        $("lyricsOutput").value = err.message;
      }
    });
    $("lyricsCopyBtn").addEventListener("click", async () => {
      const text = $("lyricsOutput").value || "";
      if (!text) return;
      const btn = $("lyricsCopyBtn");
      const originalText = "复制结果";
      try { await copyPlainText(text); btn.textContent = "已复制"; }
      catch (_) {
        $("lyricsOutput").focus(); $("lyricsOutput").select();
        btn.textContent = "请按 " + ((typeof navigator !== "undefined" && /Windows/i.test(navigator.userAgent || "")) ? "Ctrl+C" : "Command+C") + " 复制";
      }
      setTimeout(() => { btn.textContent = originalText; }, 2400);
    });
    $("clearBtn").addEventListener("click", async () => {
      if (!confirm("确认断开 Suno 连接？\n\n当前连接会被安全清除，之后可以重新连接，或换一个账号连接。")) return;
      googleLoginActive = false;
      googleLoginWaitingUntil = 0;
      $("googleLoginBtn").__fenglingLoginAttempt = null;
      $("googleLoginBtn").disabled = false;
      $("restartGoogleLoginBtn").classList.add("hidden");
      $("helperState").classList.add("hidden");
      try {
        const data = await api("/api/clear-token", { method: "POST" });
        alert(data.message || "已断开连接。");
      } catch (err) { alert(err.message || "断开失败，请重试。"); }
      await refreshStatus();
    });
    $("installHelperBtn").addEventListener("click", async () => {
      try {
        const data = await api("/api/browser-extension/install", { method: "POST" });
        $("helperGuide").textContent = data.message || "已打开登录助手安装入口。";
        $("helperGuide").dataset.kind = "install";
        $("helperGuide").classList.remove("hidden");
        $("continueHelperLoginBtn").classList.remove("hidden");
      } catch (err) {
        $("helperGuide").textContent = err.message || "暂时无法准备登录助手，请选择邮箱登录或联系客服。";
        $("helperGuide").dataset.kind = "install";
        $("helperGuide").classList.remove("hidden");
      }
    });
    $("continueHelperLoginBtn").addEventListener("click", () => {
      // 用户确认安装后重新发起短时连接，保留浏览器原有页面及未保存内容。
      // 装助手之前打开的 Suno 页面没有助手脚本，软件会用同一张票补开一个新页面。
      const button = $("googleLoginBtn");
      if (button && !button.disabled && !loginReady) {
        button.dataset.reopenConnection = "true";
        button.click();
      }
    });
    $("getChromeBtn").addEventListener("click", async () => {
      try {
        const data = await api("/api/browser/get-chrome", { method: "POST" });
        $("loginGuide").textContent = data.message || "已打开 Chrome 官方下载页。";
      } catch (err) {
        $("loginGuide").textContent = (err && err.message) || "没能打开浏览器，请手动访问 google.cn/chrome 下载 Chrome，或改用“邮箱登录”。";
      }
    });
    $("cleanupLegacyHelperBtn").addEventListener("click", async () => {
      try {
        const data = await api("/api/browser-extension/manage", { method: "POST" });
        $("helperGuide").textContent = data.message || "已打开扩展管理页。请删除旧的手动安装版，只保留商店版。";
        $("helperGuide").dataset.kind = "migration";
        $("helperGuide").classList.remove("hidden");
      } catch (err) {
        $("helperGuide").textContent = err.message || "无法打开扩展管理页，请从浏览器菜单进入扩展管理。";
        $("helperGuide").dataset.kind = "migration";
        $("helperGuide").classList.remove("hidden");
      }
    });
    (function setupDropZone() {
      const dz = $("dropZone");
      const input = $("audio");
      dz.addEventListener("click", () => input.click());
      dz.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") { e.preventDefault(); input.click(); }
      });
      input.addEventListener("change", updateSelectedFileName);
      ["dragenter", "dragover"].forEach((evt) => {
        dz.addEventListener(evt, (e) => {
          e.preventDefault();
          e.stopPropagation();
          dz.classList.add("dragover");
        });
      });
      ["dragleave", "dragend"].forEach((evt) => {
        dz.addEventListener(evt, (e) => {
          e.preventDefault();
          e.stopPropagation();
          dz.classList.remove("dragover");
        });
      });
      dz.addEventListener("drop", (e) => {
        e.preventDefault();
        e.stopPropagation();
        dz.classList.remove("dragover");
        const dropped = e.dataTransfer && e.dataTransfer.files;
        if (dropped && dropped.length) {
          input.files = dropped;
          updateSelectedFileName();
        }
      });
    })();
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });

    // ── 卡密激活 ──
    let lastLicenseError = { errorCode: "", requestId: "", supportId: "", message: "", networkDetail: "", customerError: null };
    function showLicenseError(value) {
      const box = $("licenseError");
      if (!value) { renderCustomerError(box, null, ""); return; }
      if (typeof value === "object") {
        renderCustomerError(box, value, value.message || "激活没有完成。");
      } else {
        renderCustomerError(box, null, String(value));
      }
    }
    function setMachineId(mid, pending) {
      $("licenseMachineId").textContent = mid || (pending ? "正在读取本机信息…" : "获取失败，请联系客服");
    }
    let machineIdRefreshes = 0;
    function refreshPendingMachineId() {
      // Windows 首次打开时机器码在后台读；没卡密时取状态不联网，隔几秒再取一次。
      if (machineIdRefreshes >= 20) { setMachineId("", false); return; }
      machineIdRefreshes += 1;
      setTimeout(async () => {
        if ($("licenseOverlay").classList.contains("hidden")) return;
        try {
          const data = await (await fetch("/api/license/status")).json();
          if (data?.activated) return;
          setMachineId(data?.machineId || "", Boolean(data?.machineIdPending));
          if (data?.machineIdPending && !data?.customerError) refreshPendingMachineId();
        } catch (_) { setMachineId("", false); }
      }, 3000);
    }
    async function doActivate() {
      const btn = $("licenseActivateBtn");
      // Enter also invokes this function while the native button is disabled.
      if (btn.disabled) return;
      const rawKey = ($("licenseKeyInput").value || "").trim();
      const key = rawKey ? normalizeLicenseKey(rawKey) : "";
      // 把整理后的卡密写回输入框，客户能看到实际提交的是什么。
      if (key && key !== rawKey) $("licenseKeyInput").value = key;
      if (!key) {
        const customerError = {
          errorCode: "BAD_REQUEST",
          stage: "填写卡密",
          message: "尚未输入卡密。",
          actions: ["把客服发给你的完整卡密粘贴到上方输入框", "确认卡密前后没有多余空格后再点“激活”"],
          retryable: true
        };
        lastLicenseError = {
          errorCode: customerError.errorCode,
          requestId: "",
          supportId: "",
          message: customerError.message,
          networkDetail: "",
          customerError: customerError
        };
        showLicenseError(customerError);
        $("licenseSupportCopyBtn").textContent = "复制本次问题给智能客服";
        return;
      }
      showLicenseError("");
      btn.disabled = true;
      btn.textContent = "激活中…";
      try {
        const res = await fetch("/api/license/activate", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ key })
        });
        const data = await res.json().catch(() => ({}));
        if (data && data.ok) {
          btn.textContent = "激活成功，正在进入…";
          location.reload();
          return;
        }
        lastLicenseError = {
          errorCode: String((data && data.errorCode) || "activation_failed"),
          requestId: String((data && data.requestId) || ""),
          supportId: String((data && data.supportId) || ""),
          message: String((data && data.message) || "激活失败，请检查卡密后重试。"),
          networkDetail: String((data && data.networkDetail) || ""),
          customerError: (data && data.customerError) || null
        };
        showLicenseError(lastLicenseError.customerError || lastLicenseError);
        $("licenseSupportCopyBtn").textContent = "复制本次问题给智能客服";
      } catch (err) {
        // 激活请求本身没拿到回复（例如等待太久）。先问一次本机后台的授权状态，
        // 后台活着就按实际状态处理，不直接让客户退出重开。
        let status = null;
        try {
          const statusRes = await fetch("/api/license/status");
          status = await statusRes.json();
        } catch (_) {
          status = null;
        }
        if (status && status.activated) {
          btn.textContent = "激活成功，正在进入…";
          location.reload();
          return;
        }
        if (status && status.ok) {
          const pending = {
            errorCode: "NETWORK_UNREACHABLE",
            stage: "连接授权服务",
            message: "激活请求没有在预期时间内返回结果，卡密不需要更换。",
            actions: ["检查网络、VPN 或代理后再点一次“激活”", "仍失败时复制本次问题给智能客服"],
            retryable: true
          };
          lastLicenseError = {
            errorCode: pending.errorCode, requestId: "", supportId: "",
            message: pending.message, networkDetail: "", customerError: pending
          };
          showLicenseError(pending);
          $("licenseSupportCopyBtn").textContent = "复制本次问题给智能客服";
          btn.disabled = false;
          btn.textContent = "激活";
          return;
        }
        lastLicenseError = {
          errorCode: "LOCAL_REQUEST_FAILED",
          requestId: "",
          supportId: "",
          message: "激活页面没有连接到风聆Studio 后台。",
          networkDetail: "本机后台没有响应",
          customerError: {
            errorCode: "LOCAL_REQUEST_FAILED",
            stage: "连接本机软件",
            message: "激活页面没有连接到风聆Studio 后台。",
            actions: ["完全退出风聆Studio 后重新打开", "不要从旧安装包窗口启动软件"],
            retryable: true
          }
        };
        showLicenseError(lastLicenseError.customerError);
        $("licenseSupportCopyBtn").textContent = "复制本次问题给智能客服";
      }
      btn.disabled = false;
      btn.textContent = "激活";
    }
    // 与 license_client.normalize_license_key 同一套规则：全角转半角、去零宽字符、
    // 各种横线统一、大写，并从粘贴的整段文字里取出第一张卡密按标准格式重排。
    function normalizeLicenseKey(raw) {
      let text = String(raw || "");
      try { text = text.normalize("NFKC"); } catch (_) {}
      text = text.replace(/[\u200b-\u200f\u2028\u2029\u202a-\u202e\u2060-\u2064\ufeff\u00ad\u180e]/g, "");
      text = text.replace(/[\u2010-\u2015\u2212\u2043\ufe58\ufe63\uff0d\u30fc\u2e3a\u2e3b]/g, "-").toUpperCase();
      const P = "D01|D07|QTR|HYR|MTH|YRL|LFT", S = "[\\s\\-]*", G = "([A-Z0-9]{4})";
      const compact = text.replace(/\s+/g, "");
      // 已经是完整的标准卡密：原样返回，绝不改写（XMTH-ABCD-… 不能被截成 MTH-ABCD-…）。
      if (new RegExp("^(?:[A-Z0-9]{4}(?:-[A-Z0-9]{4}){4}|(?:" + P + ")-[A-Z0-9]{4}(?:-[A-Z0-9]{4}){3})$").test(compact)) return compact;
      let m = text.match(new RegExp("(?:^|[^A-Z0-9])(" + P + ")" + S + G + S + G + S + G + S + G + "(?=$|[^A-Z0-9]|(?:" + P + "))"));
      if (m) return m.slice(1, 6).join("-");
      m = text.match(new RegExp("(?:^|[^A-Z0-9])" + G + S + G + S + G + S + G + S + G + "(?![A-Z0-9])"));
      if (m) return m.slice(1, 6).join("-");
      return text.replace(/\s+/g, "");
    }
    async function clearLocalLicense() {
      if (jobRunning) {
        alert("歌曲仍在上传，请上传完成后再更换卡密。");
        return;
      }
      if (!confirm("确认清除这台电脑上保存的激活信息？\n\n如果只是提示连不上授权服务器，这是网络、VPN 或代理的问题，卡密本身没有问题，不需要更换卡密，点“取消”后重试即可。\n\n清除后软件会回到卡密输入页，需要重新输入卡密；上传历史、Suno 登录和音频不会删除。服务器上的旧卡绑定不会自动解除。")) return;
      try {
        const res = await fetch("/api/license/clear-local", { method: "POST" });
        const data = await res.json().catch(() => ({}));
        if (!data || !data.ok) throw new Error((data && data.message) || "清除失败");
        location.reload();
      } catch (err) {
        alert("更换卡密失败：" + (err && err.message ? err.message : err));
      }
    }
    (function setupLicenseUI() {
      const copyBtn = $("licenseCopyBtn");
      copyBtn.addEventListener("click", async () => {
        const mid = $("licenseMachineId").textContent || "";
        if (!/^[a-f0-9]{32}$/i.test(mid)) {
          copyBtn.textContent = "请稍后重试";
          return;
        }
        try {
          await copyPlainText(mid);
        } catch (_) {
          const r = document.createRange();
          r.selectNodeContents($("licenseMachineId"));
          const sel = window.getSelection();
          sel.removeAllRanges(); sel.addRange(r);
          copyBtn.textContent = "请按 " + ((typeof navigator !== "undefined" && /Windows/i.test(navigator.userAgent || "")) ? "Ctrl+C" : "Command+C");
          return;
        }
        copyBtn.classList.add("copied");
        copyBtn.textContent = "已复制";
        setTimeout(() => { copyBtn.classList.remove("copied"); copyBtn.textContent = "复制"; }, 1600);
      });
      const supportBtn = $("licenseSupportCopyBtn");
      supportBtn.addEventListener("click", async () => {
        runSupportSelfCheck(supportBtn, lastLicenseError.customerError || lastLicenseError).catch(() => {});
      });
      $("licenseActivateBtn").addEventListener("click", doActivate);
      $("changeLicenseBtn").addEventListener("click", clearLocalLicense);
      $("licenseRetryBtn").addEventListener("click", async () => {
        const retry = $("licenseRetryBtn");
        if (retry.disabled) return;
        retry.disabled = true;
        // 按钮叫“重试”：连不上授权服务器、读不到本机硬件信息两种提示都让客户点“重试”。
        retry.textContent = "正在重试…";
        try { await bootLicense(true); } finally {
          retry.disabled = false;
          retry.textContent = "重试";
        }
      });
      $("licenseDegradedRetryBtn").addEventListener("click", () => { recheckDegradedLicense(true); });
      $("licenseKeyInput").addEventListener("keydown", (e) => {
        if (e.key === "Enter") { e.preventDefault(); doActivate(); }
      });
    })();
    function setupLegacyWindowsImport() {
      const bridge = window.pywebview?.api;
      if (!bridge?.import_legacy_windows_data || !/Windows/i.test(navigator.userAgent || "")) return;
      const licenseBtn = $("legacyLicenseImportBtn");
      const historyBtn = $("legacyHistoryImportBtn");
      licenseBtn.classList.remove("hidden");
      historyBtn.classList.remove("hidden");
      licenseBtn.onclick = () => importLegacyWindowsData(
        licenseBtn.dataset.manual === "1" ? "license-manual" : "license", licenseBtn);
      historyBtn.onclick = () => importLegacyWindowsData("history", historyBtn);
      // 升级用户：本机默认位置有 4.3 的卡密时，直接提示一键继承，不用再找文件夹。
      if (bridge.find_legacy_windows_license) {
        Promise.resolve(bridge.find_legacy_windows_license()).then((result) => {
          if (!result?.found) return;
          licenseBtn.textContent = "一键继承旧版卡密（检测到本机装过旧版）";
          licenseBtn.classList.remove("secondary");
          licenseBtn.classList.add("primary");
        }).catch(() => {});
      }
    }
    async function importLegacyWindowsData(kind, button) {
      if (button.disabled) return;
      button.disabled = true;
      const label = button.textContent;
      const busyLabel = "正在查找并验证旧版卡密…";
      if (kind !== "history") button.textContent = busyLabel;
      try {
        const result = await window.pywebview.api.import_legacy_windows_data(kind);
        if (result?.cancelled) return;
        if (kind !== "history" && result?.alreadySaved) {
          // 上一次点击其实已经存好了（比如界面先等超时了）：直接进软件。
          location.reload();
          return;
        }
        if (!result?.ok && result?.offerManual && kind === "license") {
          // 默认位置的旧记录用不了：说明原因，同时把按钮换成手动选文件夹，别把客户堵死。
          button.dataset.manual = "1";
          button.textContent = "手动选择旧版文件夹";
          throw new Error((result.message || "默认位置的旧版卡密无法使用。")
            + "如果旧版装在别的位置，请点「手动选择旧版文件夹」。");
        }
        if (!result?.ok) throw new Error(result?.message || "未能导入，请检查旧版数据文件夹。");
        if (kind !== "history") {
          location.reload();
        } else {
          await refreshHistory();
          $("historySummary").textContent = `已导入 ${result.imported || 0} 条旧版上传历史。`;
        }
      } catch (error) {
        if (kind !== "history") showLicenseError(error.message);
        else $("historySummary").textContent = error.message;
      } finally {
        if (button.textContent === busyLabel) button.textContent = label;
        button.disabled = false;
      }
    }
    if (typeof window.addEventListener === "function") {
      window.addEventListener("pywebviewready", setupLegacyWindowsImport);
    }
    setupLegacyWindowsImport();
    function startApp() {
      if (appStarted) return;
      appStarted = true;
      clearInterval(activationBackendPoll);
      activationBackendPoll = null;
      refreshHistory();
      refreshStatus();
      refreshLocalTempInfo();   // [2026-07-19 体验修复] ⑨：启动即显示可释放空间
      setInterval(refreshStatus, 5000);
      // 仅本地刷新文字，不新增 Suno 请求或动画；停止、导出和客服按钮不受冷却锁影响。
      setInterval(renderRateLimit, 1000);
      // 每分钟按当前日期重算"剩 X 天"，跨天自动更新（不重复打服务器）
      setInterval(function () { if (_licenseData) renderLicenseInfo(_licenseData); }, 60000);
    }
    let lastWakeCheck = 0;
    function refreshAfterWake() {
      if (document.hidden || Date.now() - lastWakeCheck < 2000) return;
      lastWakeCheck = Date.now();
      // Read-only: never replay uploads/downloads or clear an account on wake.
      if (appStarted) refreshStatus();
      else checkActivationBackendHealth();
    }
    window.addEventListener("online", refreshAfterWake);
    document.addEventListener("visibilitychange", refreshAfterWake);
    // 卡型码 → 中文名（对齐 auth_server.py PLAN_DEFS 的 plan key 与前缀）
    const PLAN_LABELS = {
      trial1: "1天试用", trial7: "7天体验", month: "月卡", quarter: "季卡",
      half: "半年卡", year: "年卡", lifetime: "永久",
      D01: "1天试用", D07: "7天体验", MTH: "月卡", QTR: "季卡",
      HYR: "半年卡", YRL: "年卡", LFT: "永久",
    };
    function planLabelFrom(data) {
      // 先用服务器直接给的中文名，其次卡型码映射，最后原样
      const raw = data.plan_name || data.card_type || data.plan || "";
      if (data.plan_name) return String(data.plan_name);
      return PLAN_LABELS[raw] || (raw ? String(raw) : "");
    }
    function fmtDate(ts) {
      const n = Number(ts);
      if (!n || !isFinite(n)) return "";
      const d = new Date(n * 1000);          // 秒级时间戳
      if (isNaN(d.getTime())) return "";
      const p = (x) => String(x).padStart(2, "0");
      return d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate());
    }
    // 剩余自然日：到期日与今天都归零到当天，按日历天算（7-06→8-04 = 29）。
    function daysUntil(expTsSec) {
      const exp = new Date(Number(expTsSec) * 1000);
      if (isNaN(exp.getTime())) return NaN;
      const now = new Date();
      const a = Date.UTC(now.getFullYear(), now.getMonth(), now.getDate());
      const b = Date.UTC(exp.getFullYear(), exp.getMonth(), exp.getDate());
      return Math.max(0, Math.round((b - a) / 86400000));
    }
    var _licenseData = null;   // 缓存最近一次授权信息，供定时重算剩余天数
    function renderLicenseInfo(data) {
      data = data || {};
      _licenseData = data;
      const chip = $("licenseChip");
      const txt = $("licenseText");
      if (!chip || !txt) return;
      const isLifetime = data.is_lifetime === true
        || data.card_type === "lifetime" || data.plan === "lifetime"
        || String(data.plan_name || "").includes("永久");
      const label = planLabelFrom(data);
      let parts = [];
      if (isLifetime) {
        parts.push("会员：" + (label || "永久") + "（永久）");
      } else {
        if (label) parts.push("会员：" + label);
        const dateStr = fmtDate(data.expires_at);
        if (dateStr) {
          let seg = "到期 " + dateStr;
          // 剩余天数：优先按 expires_at【本地自然日现算】（准且随日期走），
          // 服务端 days_left 只当没有 expires_at 时的兜底（它可能是卡的名义时长、不随今天变）。
          let daysLeft = NaN;
          if (Number(data.expires_at)) {
            daysLeft = daysUntil(data.expires_at);
          } else if (data.days_left !== undefined && data.days_left !== null) {
            daysLeft = Number(data.days_left);
          }
          if (!isNaN(daysLeft)) seg += "（剩 " + daysLeft + " 天）";
          parts.push(seg);
        }
      }
      const text = parts.join(" · ");
      if (!text) { chip.classList.add("hidden"); return; }
      txt.textContent = text;                 // textContent 防注入
      chip.classList.remove("hidden");
    }
    // 卡密已保存、只是暂时连不上授权服务器：主界面照常可用，底部显示“重新连接中”。
    let degradedLicenseTimer = null;
    function showDegradedLicense(data) {
      const bar = $("licenseDegradedBar");
      if (!bar) return;
      const err = data && data.customerError;
      const code = err ? String(err.errorCode || "") : "";
      const detail = err && err.networkDetail ? "（" + err.networkDetail + "）" : "";
      // 读不到机器码、授权服务答复异常时不说“连不上”，免得客户去折腾网络。
      $("licenseDegradedText").textContent = (!code || code === "LICENSE_SERVICE_UNREACHABLE")
        ? "卡密没有问题，暂时连不上授权服务器" + detail + "，正在重新连接。请检查 VPN 或网络，不需要重新输入卡密。"
        : String(err.message || "授权状态暂时无法确认。") + "正在自动重试，不需要重新输入卡密。";
      bar.classList.remove("hidden");
      if (!degradedLicenseTimer) degradedLicenseTimer = setInterval(() => { recheckDegradedLicense(false); }, 60000);
    }
    function hideDegradedLicense() {
      const bar = $("licenseDegradedBar");
      if (bar) bar.classList.add("hidden");
      if (degradedLicenseTimer) { clearInterval(degradedLicenseTimer); degradedLicenseTimer = null; }
    }
    // 与后端 _LICENSE_EXPLICIT_REJECTIONS 对应的客户错误码。
    const LICENSE_EXPLICIT_REJECTION_CODES = ["KEY_NOT_FOUND", "EXPIRED", "DISABLED", "MACHINE_MISMATCH",
      "NOT_ACTIVATED", "MACHINE_REBIND_REQUIRED"];
    function licenseNeedsActivation(data) {
      if (!data || data.activated) return false;
      const err = data.customerError;
      if (!err) return !data.keySaved;  // 本机已没有保存的卡密
      return LICENSE_EXPLICIT_REJECTION_CODES.indexOf(String(err.errorCode || "")) >= 0;
    }
    let degradedRecheckRunning = false;
    async function recheckDegradedLicense(manual) {
      if (degradedRecheckRunning) return;
      degradedRecheckRunning = true;
      const btn = $("licenseDegradedRetryBtn");
      if (manual && btn) { btn.disabled = true; btn.textContent = "连接中…"; }
      try {
        const res = await fetch(manual ? "/api/license/status?force=1" : "/api/license/status");
        const data = await res.json();
        if (data && data.activated && !data.degraded) {
          hideDegradedLicense();
          renderLicenseInfo(data.data || {});
        } else if (data && data.activated) {
          showDegradedLicense(data);
        } else if (data && licenseNeedsActivation(data)) {
          // 只有服务器明确拒绝（过期、作废、换机等）或本机已没有卡密，才回到激活页。
          hideDegradedLicense();
          location.reload();
        } else if (data) {
          // 连不上、读不到机器码、服务答复异常：保持主界面，继续提示并自动重试；
          // 上传、下载、分轨时后台仍会拦截。
          showDegradedLicense(data);
        }
      } catch (_) {
        // 本机后台没回复由独立的后台健康检查处理。
      } finally {
        degradedRecheckRunning = false;
        if (manual && btn) { btn.disabled = false; btn.textContent = "重试"; }
      }
    }
    async function bootLicense(force) {
      await checkActivationBackendHealth();
      let data = null;
      let licenseStatusUnavailable = false;
      try {
        // 此端点可能校验远端授权，不能套用本机健康检查的 6 秒超时。
        const res = await fetch(force ? "/api/license/status?force=1" : "/api/license/status");
        data = await res.json();
      } catch (_) {
        licenseStatusUnavailable = true;
        // 只有独立本机存活检查失败，才提示“后台断开”。
        await checkActivationBackendHealth();
      }
      if (data && data.activated) {
        $("licenseOverlay").classList.add("hidden");
        $("licenseRetryBtn").classList.add("hidden");
        $("changeLicenseBtn").classList.remove("hidden");
        renderLicenseInfo(data.data || {});
        if (data.degraded) showDegradedLicense(data); else hideDegradedLicense();
        startApp();
      } else {
        $("changeLicenseBtn").classList.add("hidden");
        setMachineId(data ? data.machineId : "", Boolean(data?.machineIdPending && !data?.customerError));
        if (data?.machineIdPending && !data?.customerError) refreshPendingMachineId();
        showLicenseError(data && data.customerError ? data.customerError
          : licenseStatusUnavailable ? "卡密状态暂未读取完成，请稍后重新打开软件；无需清除卡密或 Suno 登录。" : "");
        if (data && data.customerError) lastLicenseError = {
          errorCode: String(data.customerError.errorCode || ""),
          requestId: String(data.customerError.requestId || ""),
          supportId: String(data.customerError.supportId || ""),
          message: String(data.customerError.message || ""),
          networkDetail: String(data.customerError.networkDetail || ""),
          customerError: data.customerError
        };
        // 卡密已保存、只是连不上：给“重新连接”，不引导重输卡密。
        const unreachable = !!(data && (data.serviceUnreachable || data.retryOnly));
        $("licenseRetryBtn").classList.toggle("hidden", !unreachable && !licenseStatusUnavailable);
        $("licenseOverlay").classList.remove("hidden");
        if (unreachable) $("licenseRetryBtn").focus(); else $("licenseKeyInput").focus();
      }
    }
    activationBackendPoll = setInterval(checkActivationBackendHealth, 5000);
    bootLicense();

    let updateInstallPoll = null;
    function renderUpdateRecovery(recovery) {
      const bar = $("updateBar"), txt = $("updateBarText");
      if (!bar || !txt) return false;
      if (!recovery || !recovery.pending) {
        if (bar.classList.contains("recovery-warning")) {
          bar.classList.remove("recovery-warning");
          bar.classList.add("hidden");
          $("updateBarClose").classList.remove("hidden");
        }
        return false;
      }
      let message = recovery.message || "更新已暂停：上次更新恢复尚未完成，请联系客服。";
      if (recovery.backupPath) message += "\n原版备份位置：" + recovery.backupPath;
      message += recovery.backupPresent && recovery.failedNewPresent
        ? "\n检测到原版备份和本次失败的新包，两份副本均保留。"
        : "\n副本完整性尚未确认，请保留现有文件，由客服协助恢复。";
      txt.textContent = message;
      const btn = $("updateBarBtn");
      if (!btn.__recoveryCopying) {
        btn.disabled = false;
        btn.textContent = "复制更新排障信息";
      }
      btn.onclick = async () => {
        if (btn.__recoveryCopying) return;
        btn.__recoveryCopying = true;
        try { await runSupportSelfCheck(btn, {errorCode:"UPDATE_RECOVERY_PENDING", message:recovery.message}); }
        finally { btn.__recoveryCopying = false; }
      };
      $("updateCancelBtn").classList.add("hidden");
      $("updateBarClose").classList.add("hidden");
      if (updateInstallPoll) { clearInterval(updateInstallPoll); updateInstallPoll = null; }
      bar.classList.add("recovery-warning");
      bar.classList.remove("hidden");
      return true;
    }
    // #59 #60：更新窗口。进度只增不减；100% 只在进入重启时出现（与后台 progress 一致）。
    let updateProgressMax = 0;
    function updateNoteItems(notes) {
      // 清单里的 notes 可以是数组或换行分隔；老清单是一整段，用中文分号、句号拆成几条。
      const raw = Array.isArray(notes) ? notes : String(notes || "").split(/\r?\n|；|;\s/);
      const items = [];
      for (const part of raw) {
        for (const piece of String(part || "").split(/。(?=.)/)) {
          const text = piece.replace(/^[\s•·\-、]+/, "").replace(/[。；;，,\s]+$/, "").trim();
          if (text) items.push(text);
        }
      }
      return items.slice(0, 12);
    }
    function showUpdateDialog(show) {
      const dialog = $("updateDialog");
      if (dialog) dialog.classList.toggle("hidden", !show);
    }
    function autoShowUpdateDialog(latest) {
      // 自动检查发现新版时，同一个版本只自动弹一次；之后只留顶部细条。
      try {
        if (localStorage.getItem("fenglingUpdateDialogShown") === String(latest)) return false;
        localStorage.setItem("fenglingUpdateDialogShown", String(latest));
      } catch (_) {}
      return true;
    }
    function renderUpdateDialog(data) {
      const title = $("updateDialogTitle");
      if (!title) return;
      const latest = data.latest || "";
      title.textContent = data.installing ? ("正在更新到 v" + latest)
        : data.installError ? "这次更新没有完成" : ("发现新版本 v" + latest);
      const versions = $("updateDialogVersions");
      if (versions) versions.textContent = (data.current ? "当前 v" + data.current + " → " : "") + "新版本 v" + latest;
      const list = $("updateDialogNotes");
      if (list && typeof list.replaceChildren === "function" && typeof document !== "undefined") {
        list.replaceChildren(...updateNoteItems(data.notes).map(text => {
          const item = document.createElement("li");
          item.textContent = text;          // textContent 防注入
          return item;
        }));
      }
      const section = $("updateDialogProgress");
      if (section) section.classList.toggle("hidden", !data.installing);
      if (data.installing) {
        const percent = Math.max(updateProgressMax, Math.min(100, Math.max(0, Math.round(Number(data.progress) || 0))));
        updateProgressMax = percent;
        const label = $("updateDialogPercent");
        if (label) label.textContent = percent + "%";
        const track = $("updateDialogTrack");
        if (track && typeof track.setAttribute === "function") track.setAttribute("aria-valuenow", String(percent));
        const fill = $("updateDialogFill");
        if (fill && fill.style) fill.style.width = percent + "%";
        const phase = $("updateDialogPhase");
        if (phase) phase.textContent = percent >= 100 ? "正在重新启动风聆Studio，马上就好"
          : (data.phase || "正在准备更新");
      }
      const error = $("updateDialogError");
      if (error) {
        error.classList.toggle("hidden", !data.installError);
        error.textContent = data.installError ? (data.installError + "\n当前版本没有改动，可以重试，或改用手动下载安装。") : "";
      }
      const install = $("updateDialogInstall");
      if (install) {
        install.classList.toggle("hidden", !!data.installing);
        install.disabled = false;
        install.textContent = data.installError ? "重试更新" : "立即更新";
        install.onclick = () => startUpdateInstall();
      }
      const later = $("updateDialogLater");
      if (later) {
        later.textContent = data.installing ? "在后台继续" : "稍后";
        later.onclick = () => showUpdateDialog(false);
      }
      const cancel = $("updateDialogCancel");
      if (cancel) {
        cancel.classList.toggle("hidden", !(data.installing && data.cancelable));
        cancel.onclick = () => cancelUpdateInstall(cancel);
      }
    }
    async function cancelUpdateInstall(button) {
      button.disabled = true;
      try { await api("/api/update/cancel", {method:"POST"}); }
      catch (_) {} finally { button.disabled = false; }
    }
    async function startUpdateInstall() {
      const buttons = [$("updateBarBtn"), $("updateDialogInstall")].filter(Boolean);
      for (const button of buttons) { button.disabled = true; button.textContent = "准备更新"; }
      updateProgressMax = 0;
      showUpdateDialog(true);
      try {
        await api("/api/update/install", { method: "POST" });
        if (updateInstallPoll) clearInterval(updateInstallPoll);
        updateInstallPoll = setInterval(async function () {
          try {
            const res = await fetch("/api/update/status");
            const status = await res.json();
            renderUpdate(status, false);
            if (!status.installing && status.installError) {
              clearInterval(updateInstallPoll);
              updateInstallPoll = null;
            }
          } catch (_) {
            // 安装器关闭旧版到新版重启之间，短暂断开属于正常现象。
          }
        }, 700);
      } catch (err) {
        for (const button of buttons) { button.disabled = false; }
        const barButton = $("updateBarBtn"), dialogButton = $("updateDialogInstall");
        if (barButton) barButton.textContent = "一键更新";
        if (dialogButton) dialogButton.textContent = "立即更新";
        if (confirm((err.message || "自动更新失败") + "\n\n是否改用手动下载安装？")) {
          try { await api("/api/update/open", { method: "POST" }); } catch (_) {}
        }
      }
    }
    function renderUpdate(data, manual) {
      if (manual && data && data.manualDownload) {
        alert(data.message);
        return;
      }
      if (renderUpdateRecovery(data && data.updateRecovery)) { showUpdateDialog(false); return; }
      if (!data || (!data.hasUpdate && !data.installing)) {
        if (manual) {
          alert(data && data.error
            ? ("检查更新失败：" + data.error)
            // 兜底版本号必须随正式版同步，避免更新接口异常时显示旧版本。
            : ("当前已是最新版本（v" + ((data && data.current) || "5.0.3") + "）"));
        }
        return;
      }
      const bar = $("updateBar");
      const txt = $("updateBarText");
      if (!bar || !txt) return;
      const btn = $("updateBarBtn");
      const cancel = $("updateCancelBtn");
      if (cancel) {
        cancel.classList.toggle("hidden", !data.cancelable);
        cancel.onclick = () => cancelUpdateInstall(cancel);
      }
      renderUpdateDialog(data);
      if (data.installing) {
        // 顶部细条只写一句；进度条、阶段和剩余时间都在更新窗口里。
        txt.textContent = "正在更新到 v" + (data.latest || "") + " · " + updateProgressMax + "%";
        if (btn) {
          btn.disabled = false;
          btn.textContent = "查看进度";
          btn.onclick = () => showUpdateDialog(true);
        }
        bar.classList.remove("hidden");
        return;
      }
      updateProgressMax = 0;
      txt.textContent = data.installError ? ("自动更新未完成：" + data.installError)   // textContent 防注入
        : ("发现新版本 v" + (data.latest || "") + "，点“一键更新”或在更新窗口里查看这次改了什么");
      if (btn) {
        btn.onclick = () => startUpdateInstall();
        btn.disabled = false;
        btn.textContent = data.installError ? "重试更新" : "一键更新";
      }
      const close = $("updateBarClose");
      if (close) close.onclick = () => bar.classList.add("hidden");
      bar.classList.remove("hidden");
      if (manual || data.installError || autoShowUpdateDialog(data.latest)) showUpdateDialog(true);
    }
    async function bootUpdate(manual) {
      let data = null;
      try {
        const res = await fetch(manual ? "/api/update/check" : "/api/update/status", {
          method: manual ? "POST" : "GET"
        });
        data = await res.json().catch(() => ({}));
      } catch (err) {
        if (manual) alert("检查更新失败，请确认网络连接后重试。");
        return;                              // 自动检查失败静默，不影响主流程
      }
      renderUpdate(data, !!manual);
    }
    $("checkUpdateBtn").addEventListener("click", function () { bootUpdate(true); });
    // 后台线程需要几秒拉到结果，稍等再查一次；都失败就算了
    setTimeout(function () { bootUpdate(false); }, 2500);
    setTimeout(function () { bootUpdate(false); }, 8000);
  </script>
  <meta name="fengling-download-token" content="__FENGLING_DOWNLOAD_TOKEN__" data-max-batch="__FENGLING_DOWNLOAD_MAX_BATCH__">
  <script src="/assets/suno-download.js" defer></script>
  <script src="/assets/upload-sound.js" defer></script>
  <meta name="fengling-stem-token" content="__FENGLING_STEM_TOKEN__">
  <link rel="stylesheet" href="/assets/stem-ui.css">
  <script src="/assets/stem-ui.js" defer></script>
  <script id="fl3StageScript">
    // 3.0 呈现层：只读页面已有的状态（选中的文件、登录点、停止按钮、限流卡、进度文字），
    // 驱动导航强调色和上传页状态区。不发网络请求，不改上传、登录、授权任何流程。
    (() => {
      const root = document.documentElement;
      const q = (id) => document.getElementById(id);
      const markTab = (tabId) => { if (tabId) root.dataset.flTab = tabId; };
      const syncTab = () => { const active = document.querySelector(".tab-panel.active"); markTab(active ? active.id : "tabUpload"); };
      const tabObserver = new MutationObserver(syncTab);
      document.querySelectorAll(".tab-panel").forEach((panel) => tabObserver.observe(panel, { attributes: true, attributeFilter: ["class"] }));
      syncTab();

      // ── 登录页 ──
      const tabBtn = (tabId) => document.querySelector('.tab-btn[data-tab="' + tabId + '"]');
      const goTab = (tabId) => { const btn = tabBtn(tabId); if (btn) btn.click(); };
      let userPickedTab = false, startupDecided = false, autoLoginAt = 0;
      document.querySelectorAll(".tab-btn").forEach((btn) => btn.addEventListener("click", (event) => { if (event.isTrusted) userPickedTab = true; }));
      const loginDot = q("loginDot"), loginText = q("loginText"), flLogin = q("flLogin");
      const pill = loginDot && loginDot.parentElement;
      if (pill) {
        pill.classList.add("fl-login-link");
        pill.setAttribute("role", "button");
        pill.setAttribute("tabindex", "0");
        pill.setAttribute("aria-label", "打开 Suno 登录页");
        pill.addEventListener("click", () => goTab("tabLogin"));
        pill.addEventListener("keydown", (event) => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); goTab("tabLogin"); } });
      }
      const goUpload = q("flGoUpload"), goLogin = q("flGoLogin");
      if (goUpload) goUpload.addEventListener("click", () => goTab("tabUpload"));
      if (goLogin) goLogin.addEventListener("click", () => goTab("tabLogin"));
      function loginState() {
        const text = (loginText && loginText.textContent || "").trim();
        if (loginDot && loginDot.classList.contains("ok")) return "ok";
        if (!text || text === "检查登录中" || /检查|暂未确认/.test(text)) return "checking";
        if (/等待|等你|浏览器|窗口|助手|待续期|正在|恢复/.test(text)) return "pending";
        return "off";
      }
      function renderLogin() {
        const state = loginState();
        root.dataset.flLogin = state;
        if (!flLogin) return state;
        const text = (loginText && loginText.textContent || "").trim();
        const detail = (loginText && loginText.title || "").trim();
        const extra = detail && detail !== text ? detail : "";
        const copy = {
          ok: ["已连接", "已连接", "Suno 已连接", text + "。可以去上传了。"],
          checking: ["检查中", "检查中", "正在检查 Suno 登录", extra || "稍等几秒，软件在确认这台电脑上的 Suno 连接。"],
          pending: ["进行中", /待续期/.test(text) ? "待续期" : "进行中", text, extra || "按下面的提示在浏览器里完成，连好后这里会自动变成「已连接」。"],
          off: ["未连接", "未连接", text === "Suno 未连接" || !text ? "先连接 Suno 账号" : text, extra || "点下面的「连接 Suno 账号」，推荐用 Google 登录。"],
        }[state];
        flLogin.dataset.state = state;
        q("flLoginLive").textContent = copy[0];
        q("flLoginTag").textContent = copy[1];
        if (q("flLoginTitle").textContent !== copy[2]) q("flLoginTitle").textContent = copy[2];
        q("flLoginDesc").textContent = copy[3];
        if (goUpload) goUpload.classList.toggle("hidden", state !== "ok");
        // 启动时只判断一次：还没连上 Suno、用户也没自己点过导航，就停在登录页。
        const active = document.querySelector(".tab-panel.active");
        if (!startupDecided && state !== "checking") {
          startupDecided = true;
          if (state !== "ok" && !userPickedTab && active && active.id === "tabUpload") { goTab("tabLogin"); autoLoginAt = Date.now(); }
        } else if (autoLoginAt && state === "ok") {
          // 启动时只是暂时没确认（例如自动续期），半分钟内连上了、用户也没自己点过导航，就回到上传页。
          if (!userPickedTab && Date.now() - autoLoginAt < 30000 && active && active.id === "tabLogin") goTab("tabUpload");
          autoLoginAt = 0;
        }
        return state;
      }
      if (loginDot && loginText) {
        const loginWatcher = new MutationObserver(() => requestAnimationFrame(renderLogin));
        loginWatcher.observe(loginDot, { attributes: true, attributeFilter: ["class"] });
        loginWatcher.observe(loginText, { attributes: true, childList: true, characterData: true, subtree: true });
      }
      renderLogin();

      const stage = q("flStage");
      const wave = q("flWave");
      const progressText = q("progressText");
      if (!stage || !wave || !progressText) return;
      const BAR_COUNT = 56;
      const bars = [];
      for (let i = 0; i < BAR_COUNT; i += 1) { const bar = document.createElement("i"); wave.appendChild(bar); bars.push(bar); }
      function seededHeights(seed) {
        let h = 2166136261;
        for (const ch of String(seed)) { h ^= ch.charCodeAt(0); h = Math.imul(h, 16777619) >>> 0; }
        return bars.map((_, i) => {
          h ^= h << 13; h >>>= 0; h ^= h >>> 17; h ^= h << 5; h >>>= 0;
          const envelope = 0.55 + 0.45 * Math.sin((i / BAR_COUNT) * Math.PI);
          return 18 + 72 * envelope * (0.45 + 0.55 * ((h % 1000) / 1000));
        });
      }
      function setHeights(heights) { bars.forEach((bar, i) => { bar.style.height = Math.max(8, Math.min(100, heights[i])).toFixed(1) + "%"; }); }
      setHeights(seededHeights("fengling-studio"));

      function fmtSize(bytes) { return bytes >= 1048576 ? (bytes / 1048576).toFixed(1) + " MB" : Math.max(1, Math.round(bytes / 1024)) + " KB"; }
      function fmtTime(seconds) { const s = Math.max(0, Math.round(seconds)); return Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0"); }
      let decodeToken = 0;
      async function describeFile(file) {
        const token = ++decodeToken;
        const meta = q("flTrackMeta");
        const ext = (String(file.name).split(".").pop() || "").toUpperCase();
        const base = [ext, fmtSize(file.size)].filter(Boolean).join(" · ");
        if (meta) { meta.textContent = base; meta.classList.remove("hidden"); }
        setHeights(seededHeights(file.name + ":" + file.size));
        // 只在本页内读文件画真实波形；太大的文件不解码，免得老机器卡顿。失败就保留占位波形。
        const Ctx = window.AudioContext || window.webkitAudioContext;
        if (!Ctx || file.size > 60 * 1048576) return;
        let ctx = null;
        try {
          const data = file.arrayBuffer ? await file.arrayBuffer() : await new Promise((resolve, reject) => {
            const reader = new FileReader(); reader.onload = () => resolve(reader.result); reader.onerror = reject; reader.readAsArrayBuffer(file);
          });
          if (token !== decodeToken) return;
          ctx = new Ctx();
          const buffer = await new Promise((resolve, reject) => {
            const pending = ctx.decodeAudioData(data, resolve, reject);
            if (pending && pending.then) pending.then(resolve, reject);
          });
          if (token !== decodeToken) return;
          const channel = buffer.getChannelData(0);
          const step = Math.max(1, Math.floor(channel.length / BAR_COUNT));
          const peaks = [];
          for (let i = 0; i < BAR_COUNT; i += 1) {
            let peak = 0;
            const end = Math.min(channel.length, (i + 1) * step);
            for (let j = i * step; j < end; j += 32) { const v = Math.abs(channel[j]); if (v > peak) peak = v; }
            peaks.push(peak);
          }
          const top = Math.max.apply(null, peaks) || 1;
          setHeights(peaks.map((v) => 10 + 90 * (v / top)));
          if (meta) meta.textContent = fmtTime(buffer.duration) + " · " + base;
        } catch (_) {
          // 解析不了（个别 aif、受损文件）不影响上传，波形保持占位。
        } finally {
          if (ctx && ctx.close) { try { ctx.close(); } catch (_) {} }
        }
      }

      const COPY = {
        idle: ["01 / 选择歌曲", "待命", "等待歌曲", "把歌曲拖进来", "支持 mp3、wav、m4a、aif、aiff，选好后会先检查格式。", 1],
        login: ["02 / 连接 Suno", "待连接", "还差一步", "先连接 Suno 账号", "到左侧「Suno 登录」页连接账号，连好就能开始上传。", 2],
        ready: ["03 / 准备上传", "就绪", "可以开始", "一切就绪", "", 3],
        running: ["03 / 上传中", "运行中", "正在上传", "上传正在进行", "进度在下面实时更新，完成后会记进「上传历史」。", 3],
        limited: ["03 / 等待重试", "等待中", "Suno 限流", "Suno 暂时限制请求", "不是卡密或音频的问题，按下面的倒计时等一等，不用反复点。", 3],
        failed: ["03 / 需要处理", "已停止", "没有成功", "需要处理一下", "下面写了原因和建议的步骤，处理好再点「开始上传」。", 3],
        done: ["04 / 上传完成", "完成", "已保存到历史", "上传完成", "结果已记进「上传历史」，点「打开结果」可以直接查看。", 4],
      };
      let seq = 0, fileSeq = 0, doneSeq = -1, failSeq = -1, wasDone = false, wasFailed = false, fileKey = "";
      function currentMode() { const picked = document.querySelector('input[name="uploadMode"]:checked'); return picked && picked.value === "perfect" ? "perfect" : "fast"; }
      function render() {
        const input = q("audio");
        const file = input && input.files && input.files.length ? input.files[0] : null;
        const key = file ? [file.name, file.size, file.lastModified].join("|") : "";
        if (key !== fileKey) { fileKey = key; fileSeq = ++seq; if (file) describeFile(file); else { decodeToken += 1; const meta = q("flTrackMeta"); if (meta) meta.classList.add("hidden"); } }
        const done = progressText.classList.contains("done");
        const failed = progressText.classList.contains("failed");
        if (done && !wasDone) doneSeq = ++seq;
        if (failed && !wasFailed) failSeq = ++seq;
        wasDone = done; wasFailed = failed;
        const stop = q("stopBtn");
        const running = !!(stop && !stop.disabled);
        const rate = q("rateLimitCard");
        const limited = !!(rate && !rate.classList.contains("hidden"));
        const dot = q("loginDot");
        const loggedIn = !!(dot && dot.classList.contains("ok"));
        let state;
        if (running) state = limited ? "limited" : "running";
        else if (limited) state = "limited";
        else if (failed && failSeq > fileSeq) state = "failed";
        else if (done && doneSeq > fileSeq) state = "done";
        else if (!file) state = "idle";
        else if (!loggedIn) state = "login";
        else state = "ready";
        const copy = COPY[state].slice();
        const modeName = currentMode() === "perfect" ? "完美上传" : "快速上传";
        if (state === "ready") {
          copy[0] = "03 / " + modeName;
          copy[4] = currentMode() === "perfect" ? "完美上传更重视原曲听感，用时会长一些。点下面的「开始上传」。" : "快速上传适合日常翻唱。点下面的「开始上传」。";
        }
        if (state === "running") copy[0] = "03 / " + modeName;
        stage.dataset.state = state;
        stage.toggleAttribute("data-has-file", !!file);
        q("flStageStep").textContent = copy[0];
        q("flStageLive").textContent = copy[1];
        q("flStageTag").textContent = copy[2];
        if (q("flStageTitle").textContent !== copy[3]) q("flStageTitle").textContent = copy[3];
        q("flStageDesc").textContent = copy[4];
        if (goLogin) goLogin.classList.toggle("hidden", state !== "login");
        const bar = q("bar");
        const pct = bar ? parseFloat(bar.style.width) || 0 : 0;
        const lit = state === "idle" || state === "login" ? 0 : Math.round(BAR_COUNT * Math.max(0, Math.min(100, pct)) / 100);
        bars.forEach((b, i) => b.classList.toggle("on", i < lit));
      }
      let queued = false;
      const schedule = () => { if (queued) return; queued = true; requestAnimationFrame(() => { queued = false; render(); }); };
      const watcher = new MutationObserver(schedule);
      ["progressText", "loginDot", "stopBtn", "rateLimitCard", "dzFileName", "bar"].forEach((id) => {
        const el = q(id);
        if (el) watcher.observe(el, { attributes: true, childList: true, characterData: true, subtree: true });
      });
      const input = q("audio");
      if (input) input.addEventListener("change", schedule);
      document.querySelectorAll('input[name="uploadMode"]').forEach((radio) => radio.addEventListener("change", schedule));
      render();
    })();
  </script>
  <script>
    // 3.0.2 #80 圣诞节日装饰：按客户电脑本地日期 12-18 到 12-26 自动出现，之后自动消失；
    // 「收起圣诞装饰」只在本机记住当年，明年同一时段会再出现。纯展示，不发请求、不碰上传。
    (() => {
      const KEY = "fengling-xmas-decor";
      const root = document.documentElement;
      const offBtn = document.getElementById("flXmasOff");
      const inSeason = (d) => d.getMonth() === 11 && d.getDate() >= 18 && d.getDate() <= 26;
      const dismissed = (d) => {
        try { return window.localStorage.getItem(KEY) === "off-" + d.getFullYear(); } catch (_) { return false; }
      };
      const apply = (d) => {
        const on = inSeason(d) && !dismissed(d);
        root.classList.toggle("fl-xmas-on", on);
        return on;
      };
      if (offBtn) {
        offBtn.addEventListener("click", () => {
          const now = new Date();
          try { window.localStorage.setItem(KEY, "off-" + now.getFullYear()); } catch (_) {}
          apply(now);
        });
      }
      window.__flXmasApply = (d) => apply(d instanceof Date ? d : new Date());
      apply(new Date());
      setInterval(() => apply(new Date()), 30 * 60 * 1000);
    })();
  </script>
</body>
</html>
"""


class Job:
    def __init__(
        self,
        proc: subprocess.Popen[str],
        history_id: str = "",
        title: str = "",
        upload_mode: str = "",
        started_at: Optional[float] = None,
    ):
        # 上传 reader、收尾线程与 HTTP 轮询线程会同时读取日志和摘要。
        # 任务自己的状态锁只保护这一份 Job 数据，避免拿全局 job_lock 做
        # 序列化时阻塞新任务/退出协调；所有对外快照都必须经过下面的方法。
        self._state_lock = threading.RLock()
        self.proc = proc
        self.history_id = history_id
        self.notification_id = uuid.uuid4().hex
        # One backend grant per live task, shared by every open UI window.
        # A lost grant response deliberately stays claimed: a chime is optional,
        # replaying it must never affect or restart the upload.
        self._completion_sound_claimed = False
        self.title = title
        self.upload_mode = upload_mode
        self.started_at = started_at or time.time()
        self.logs: "queue.Queue[str]" = queue.Queue()
        self.lines: list[str] = []
        self.finished_code: Optional[int] = None
        # 子进程退出不等于任务完成：reader 还要读取 SUCCESS_SUMMARY、写历史、
        # 决定最终状态并准备结果页。只有这些收尾全部结束，清理和下一次上传
        # 才能进入；否则会在这个窗口删掉本次成功凭据并把成功误判成失败。
        self.finalized: bool = False
        self.summary: dict[str, Any] = {}
        self.power_guard: Optional[subprocess.Popen[Any]] = None
        # [2026-07-19 默认整曲] 记录本任务是否由 fast-restore 失败回退而来（供历史文案标注）
        self.fallback_from: str = ""
        # [2026-07-19 体验修复] ⑦：render=False 的任务不要求最终音频；成功判定收紧时用
        self.render: bool = True
        # [2026-07-19 体验修复] ⑦：finish_job_history 写最终裁决（success/failed/stopped），
        # 前端只在 finalStatus=="success" 时才显示 100%
        self.final_status: str = ""
        # [2026-07-19 体验修复] ④⑤：任务发起时捕获的上传账号标识，写进历史记录
        self.account_label: str = ""
        # 仅内部用于把迟到的冷却事件归给发起上传的账号，不进入 UI/诊断。
        self.cooldown_account_key: str = ""
        # An on-disk cooldown never implies a running retry. This flag belongs
        # only to this live child process and is revoked before stop/finalization.
        self._auto_retry_scheduled: bool = False
        self._auto_retry_stopped: bool = False

    @property
    def running(self) -> bool:
        with self._state_lock:
            return not self.finalized

    def append(self, text: str) -> None:
        with self._state_lock:
            self.lines.append(text)
            if len(self.lines) > 1200:
                self.lines = self.lines[-1200:]

    def text(self) -> str:
        with self._state_lock:
            return "".join(self.lines)

    def line_items(self) -> list[str]:
        with self._state_lock:
            return list(self.lines)

    def summary_snapshot(self) -> dict[str, Any]:
        with self._state_lock:
            return dict(self.summary)

    def update_summary(self, values: dict[str, Any]) -> None:
        with self._state_lock:
            self.summary.update(values)

    def set_summary_value(self, key: str, value: Any) -> None:
        with self._state_lock:
            self.summary[key] = value

    def set_finished_code(self, code: int) -> None:
        with self._state_lock:
            self.finished_code = code
            self._auto_retry_scheduled = False

    def set_final_status(self, status: str) -> None:
        with self._state_lock:
            self.final_status = status
            self._auto_retry_scheduled = False

    def mark_finalized(self) -> None:
        with self._state_lock:
            self.finalized = True
            self._auto_retry_scheduled = False

    def set_auto_retry(self, scheduled: bool) -> None:
        with self._state_lock:
            self._auto_retry_scheduled = bool(scheduled is True and not self._auto_retry_stopped
                                              and not self.finalized and self.finished_code is None
                                              and not self.final_status)

    def stop_auto_retry(self) -> None:
        with self._state_lock:
            self._auto_retry_stopped = True
            self._auto_retry_scheduled = False

    def auto_retry_scheduled(self) -> bool:
        with self._state_lock:
            return bool(self._auto_retry_scheduled and not self._auto_retry_stopped
                        and not self.finalized and self.finished_code is None and not self.final_status
                        and self.proc.poll() is None)

    def status_snapshot(self) -> dict[str, Any]:
        with self._state_lock:
            return {
                "running": not self.finalized,
                "logs": "".join(self.lines),
                "code": self.finished_code,
                "finalStatus": self.final_status,
                "notificationId": self.notification_id,
                "summary": dict(self.summary),
            }

    def claim_completion_sound(self, notification_id: str) -> bool:
        with self._state_lock:
            if (notification_id != self.notification_id or not self.finalized
                    or self.finished_code != 0 or self.final_status != "success"
                    or self._completion_sound_claimed):
                return False
            self._completion_sound_claimed = True
            return True


def log(message: str) -> None:
    with _log_lock:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        try:
            if LOG_FILE.stat().st_size >= _LOG_ROTATE_BYTES:
                rotated = LOG_FILE.with_suffix(LOG_FILE.suffix + ".1")
                try:
                    rotated.unlink()
                except FileNotFoundError:
                    pass
                os.replace(LOG_FILE, rotated)
        except FileNotFoundError:
            pass
        except OSError:
            # 日志轮转失败不能影响上传主流程；继续追加当前日志即可。
            pass
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + message + "\n")


_STEM_REQUEST_STAGES = {"request_guard", "request_parse", "request_action"}
_STEM_REQUEST_ROUTES = {
    "/api/stems/local-file": "local_file", "/api/stems/start": "start",
    "/api/stems/resume": "resume", "/api/stems/refresh": "refresh",
    "/api/stems/pause": "pause", "/api/stems/new": "new",
    "/api/stems/defer": "defer", "/api/stems/select": "select",
    "/api/stems/export": "export", "/api/stems/status": "status",
    "/api/stems/export/status": "export_status", "/api/stems/sound-claim": "sound_claim",
}
if compat.IS_WINDOWS:
    _STEM_REQUEST_ROUTES.update({
        "/api/stems/web/prepare": "web_prepare",
        "/api/stems/web/results": "web_results",
        "/api/stems/web/import": "web_import",
    })
_STEM_REQUEST_CATEGORIES = set(_STEM_REQUEST_ROUTES.values()) | {"media", "unknown"}
_STEM_REQUEST_CODES = {
    "REQUEST_INVALID", "REQUEST_FAILED", "REQUEST_FORBIDDEN", "REQUEST_TOKEN", "REQUEST_NOT_FOUND",
    "LICENSE_REQUIRED", "LICENSE_SERVICE_UNREACHABLE", "LICENSE_SERVICE_ERROR", "MACHINE_ID_UNAVAILABLE", "READ_ONLY", "SOURCE_SIZE", "SOURCE_FORMAT", "SOURCE_STATE", "LOCAL_SOURCE_REMOVED",
    "ACCOUNT_BINDING", "BUSY", "CLOSED", "CONFIRM_COST", "CONFIRM_REVIEW", "INVALID_MODE",
    "NOT_CONNECTED", "NO_RECEIPT", "PREPARATION_FAILED", "RESULT_MISMATCH", "STATE_FAILED",
    "TASK_NOT_FOUND", "APP_CLOSING", "EXPORT_BUSY", "EXPORT_NOT_FOUND", "EXPORT_EXPIRED",
    "INVALID_EXPORT", "INVALID_ARCHIVE", "INVALID_FORMAT", "INVALID_LINK", "NO_ADAPTER",
    "RESULT_DOWNLOAD", "RESULT_PERMISSION", "RESULT_PREPARING", "SOURCE_NOT_READY", "STEM_BUSY",
}
_STEM_REQUEST_EVENT_RE = re.compile(
    r"(?:\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} )?"
    r"\[STEM_REQUEST\] stage=([a-z_]+) request=([a-z_]+) errorCode=([A-Z_]+) httpStatus=([1-5]\d{2})\Z")


def _safe_stem_request_event(stage, category, code, status):
    from stem_jobs import DIAGNOSTIC_CODES
    if (not isinstance(stage, str) or stage not in _STEM_REQUEST_STAGES
            or not isinstance(category, str) or category not in _STEM_REQUEST_CATEGORIES
            or not isinstance(code, str) or code not in _STEM_REQUEST_CODES | DIAGNOSTIC_CODES
            or type(status) is not int or not 100 <= status <= 599):
        return None
    return f"[STEM_REQUEST] stage={stage} request={category} errorCode={code} httpStatus={status}"


def log_stem_request_error(stage, route, code, status):
    """Only fixed request metadata; status is this handler's HTTP response."""
    path = route.split("?", 1)[0] if isinstance(route, str) else ""
    category = _STEM_REQUEST_ROUTES.get(path, "media" if path.startswith(("/api/stems/audio/", "/api/stems/download/")) else "unknown")
    event = _safe_stem_request_event(stage, category, code, status)
    if event is None:
        stage = stage if isinstance(stage, str) and stage in _STEM_REQUEST_STAGES else "request_action"
        status = status if type(status) is int and 100 <= status <= 599 else 500
        event = _safe_stem_request_event(stage, category, "REQUEST_FAILED", status)
    try:
        log(event)
    except OSError:
        pass  # Observability must not change the request or retry semantics.


def read_json(path: Path, default: Any = None) -> Any:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except Exception:
        return default
    try:
        return json.loads(text)
    except Exception:
        # 并发写入可能把多段 JSON 拼在一起（token 文件被扩展高频重写时的竞态）：取第一个完整对象
        try:
            obj, _ = json.JSONDecoder().raw_decode(text.lstrip("﻿ \t\r\n"))
            return obj
        except Exception:
            return default


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | compat.O_NOFOLLOW
    mode = 0o600 if path in {TOKEN_FILE, TOKEN_CAPTURE_BLOCK_FILE, BROWSER_BRIDGE_FILE} else 0o644
    fd = compat.os_open(temporary, flags, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        if mode == 0o600:
            try:
                os.chmod(path, mode)
            except OSError:
                pass
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def now_text() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def history_items() -> list[dict[str, Any]]:
    with _history_lock:
        # 文件损坏时先备份 .corrupt 再返回空，避免下一次写入直接把损坏内容清零、丢掉可能可救的历史
        if HISTORY_FILE.exists():
            try:
                raw = HISTORY_FILE.read_text(encoding="utf-8-sig")
                items = json.loads(raw)
                # 历史版本或人工修复可能留下 null/字符串等非对象元素。
                # 读取层直接过滤，所有展示、诊断和清理接口都只接收 dict。
                return (
                    [item for item in items if isinstance(item, dict)]
                    if isinstance(items, list)
                    else []
                )
            except Exception:
                try:
                    backup = HISTORY_FILE.with_suffix(HISTORY_FILE.suffix + f".corrupt-{int(time.time())}")
                    shutil.copy2(HISTORY_FILE, backup)
                    log(f"history file corrupt, backed up to {backup}")
                except Exception:
                    pass
                return []
        return []


def _history_items_readonly() -> list[dict[str, Any]]:
    """Read history for passive UI hints without repair, backup, or logging.

    Opening the FAQ must remain a genuinely read-only operation. The normal
    history reader intentionally preserves corrupt files by writing a backup;
    that recovery side effect is useful elsewhere but is not appropriate for a
    simple help-page GET request.
    """
    try:
        raw = HISTORY_FILE.read_text(encoding="utf-8-sig")
        items = json.loads(raw)
    except Exception:
        return []
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


_FAILURE_MESSAGES: dict[str, str] = {
    "PLATFORM_REJECTED": "当前音频被 Suno 拒绝，请更换音频后再试",
    "FINAL_EXPORT_FAILED": "Suno 没有完成最终作品生成，当前进度已保留；稍后重新选择同一文件可继续",
    "INCOMPLETE_RESULT": "云端最终处理未完成，请重新上传",
    "SERVICE_BUSY": "Suno 暂时限制了请求，恢复时间尚未确认；请停止重复提交，稍后只重试一次",
    "SERVICE_CONFLICT": "Suno 返回请求冲突，具体原因尚未确认；请先查看是否有任务正在进行，仍失败时复制排障信息",
    "SERVICE_FORBIDDEN": "Suno 拒绝了本次请求，请重新连接 Suno 账号后再试",
    "UPLOAD_ALREADY_RUNNING": "当前正在清理临时文件，或已有上传任务正在进行，请等当前任务结束后再继续",
    "RUNTIME_MISSING": "软件运行组件不完整，请重新安装最新版后再试",
    "BAD_FILE": "音频文件已损坏或格式不受支持，请重新下载或导出后再试",
    "NETWORK": "网络连接异常，恢复网络后重新选择同一文件可继续",
    "DISK_FULL": "电脑磁盘空间不足，请清理空间后重试",
    "LICENSE": "软件授权校验失败，请联系客服",
    "AUTH_EXPIRED": "Suno 登录已过期，请重新登录后再试",
    "UNKNOWN": "上传失败，请导出诊断报告后联系客服",
}

_NETWORK_DETAIL_MESSAGES: dict[str, str] = {
    "dns_failure": "域名解析失败",
    "timeout": "连接超时",
    "tls_certificate": "安全证书校验失败（常见于系统时间不准，或网络代理替换了证书）",
    "tls_handshake": "安全连接握手失败（常见于 VPN 或网络线路不稳定）",
    "connection_refused": "目标拒绝连接",
    "connection_reset": "连接被中途重置",
    "proxy_failure": "系统代理或加速器连接失败",
    "connection_closed": "远端提前关闭连接",
    "http_error": "服务返回异常状态",
    "server_error": "服务暂时异常",
    "redirect_refused": "服务返回了意外跳转",
    "preflight_redirect": "服务返回了意外跳转",
    "invalid_response": "服务响应格式异常",
    "unknown_network_error": "网络请求未完成",
}


_LICENSE_ROUTE_LABELS = {"direct": "直连", "system_proxy": "系统代理"}


def _safe_license_route(value: Any) -> str:
    text = str(value or "")
    return text if text in _LICENSE_ROUTE_LABELS else ""


def customer_network_detail(code: Any) -> str:
    return _NETWORK_DETAIL_MESSAGES.get(str(code or "").strip(), "")


def failure_details(code: str, text: str = "") -> dict[str, Any]:
    """生成适合客服阅读的结构化原因，不回显内部流程、网址或原始日志。"""
    key = str(code or "UNKNOWN").strip().upper()
    raw = str(text or "").lower()
    stage_map = {
        "RUNTIME_MISSING": "本机环境检查",
        "BAD_FILE": "音频读取",
        "DISK_FULL": "本机文件处理",
        "LICENSE": "软件授权校验",
        "AUTH_EXPIRED": "Suno 登录校验",
        "NETWORK": "在线传输",
        "SERVICE_BUSY": "Suno 服务响应",
        "SERVICE_CONFLICT": "Suno 服务响应",
        "SERVICE_FORBIDDEN": "Suno 权限校验",
        "UPLOAD_ALREADY_RUNNING": "本机任务检查",
        "PLATFORM_REJECTED": "Suno 内容处理",
        "FINAL_EXPORT_FAILED": "云端作品生成",
        "INCOMPLETE_RESULT": "云端结果确认",
        "UNKNOWN": "未能确定",
    }
    advice_map = {
        "RUNTIME_MISSING": ["重新安装官网提供的最新版", "不要只复制 App 内部文件"],
        "BAD_FILE": ["先在本机完整播放音频", "重新导出后再上传"],
        "DISK_FULL": ["至少释放 2 GB 磁盘空间后重试"],
        "LICENSE": ["复制排障信息给客服核对卡密状态"],
        "AUTH_EXPIRED": ["重新连接同一个 Suno 账号后重试"],
        "NETWORK": ["检查 VPN/代理线路", "恢复网络后重新选择同一文件"],
        "SERVICE_BUSY": ["停止连续点击上传或新建重复任务", "如果页面提供冷却倒计时，请先等待结束；这不保证届时一定恢复", "稍后只重试一次；仍被限制时复制排障信息给客服"],
        "SERVICE_CONFLICT": ["先查看是否有上传或清理任务正在进行", "不要重复提交；任务结束后只重试一次", "仍失败时复制本次问题给智能客服，不要仅凭 409 判断为限流"],
        "SERVICE_FORBIDDEN": ["重新连接同一个 Suno 账号", "确认 Suno 网页本身可以正常打开"],
        "UPLOAD_ALREADY_RUNNING": ["等待当前上传或清理结束", "若页面没有任务，完全退出软件后重新打开"],
        "PLATFORM_REJECTED": ["更换音频后重试"],
        "FINAL_EXPORT_FAILED": ["稍后选择同一文件继续，已完成进度会保留"],
        "INCOMPLETE_RESULT": ["稍后重新上传并保留本次诊断报告"],
        "UNKNOWN": ["把完整诊断 ZIP 发给客服"],
    }
    observations: list[str] = []
    checks = (
        (("reset by peer", "connection reset"), "连接被中途重置"),
        (("certificate verify",), "安全证书校验失败"),
        (("ssl", "tls"), "安全连接握手异常"),
        (("timed out", "timeout", "超时"), "连接发生超时"),
        (("proxy", "代理"), "系统代理或加速器参与了连接"),
        (("429", "rate limit", "too many requests"), "服务返回请求繁忙"),
        (("401", "unauthorized"), "登录状态被服务拒绝"),
        (("ffmpeg", "ffprobe", "moov atom", "invalid data"), "本机无法正常读取音频"),
        (("no space left", "enospc"), "磁盘可用空间不足"),
    )
    for markers, label in checks:
        if any(marker in raw for marker in markers) and label not in observations:
            observations.append(label)
    exit_match = re.search(r"退出码\s*=\s*(-?\d+)", str(text or ""))
    if exit_match and exit_match.group(1) != "0":
        observations.append("任务进程异常退出，代码 " + exit_match.group(1))
    return {
        "stage": stage_map.get(key, stage_map["UNKNOWN"]),
        "retryable": key in {
            "NETWORK", "SERVICE_BUSY", "SERVICE_CONFLICT", "SERVICE_FORBIDDEN",
            "UPLOAD_ALREADY_RUNNING", "FINAL_EXPORT_FAILED", "INCOMPLETE_RESULT", "AUTH_EXPIRED",
        },
        "observations": observations[:5],
        "recommendedActions": advice_map.get(key, advice_map["UNKNOWN"]),
    }


_CUSTOMER_ERROR_GUIDANCE: dict[str, dict[str, Any]] = {
    "AUDIO_VIDEO_SELECTED": {
        "stage": "选择文件",
        "message": "你选择的是视频文件，风聆Studio 只能上传音频。",
        "actions": ["请先把视频导出为 MP3、WAV 或 M4A", "重新选择导出的音频文件"],
        "retryable": False,
    },
    "AUDIO_TYPE_UNSUPPORTED": {
        "stage": "选择文件",
        "message": "这个文件不是受支持的音频格式。",
        "actions": ["请选择 MP3、WAV、M4A、AIF、AIFF 或 FLAC", "不要只修改文件后缀，请从原软件重新导出"],
        "retryable": False,
    },
    "AUDIO_EMPTY": {
        "stage": "读取音频",
        "message": "这个文件没有可读取的内容，可能尚未下载完成或是云端占位文件。",
        "actions": ["先在电脑上完整播放一次", "重新下载或重新导出后再上传"],
        "retryable": False,
    },
    "AUDIO_CONTAINER_MISMATCH": {
        "stage": "识别音频格式",
        "message": "文件后缀和真实格式不一致，不能直接上传。",
        "actions": ["不要手动改文件后缀", "请从音频软件重新导出为 MP3、WAV 或 M4A"],
        "retryable": False,
    },
    "AUDIO_NO_STREAM": {
        "stage": "读取音频",
        "message": "文件里没有检测到可用的音轨，可能选到了视频或空文件。",
        "actions": ["先确认文件能正常播放并有声音", "重新导出为 MP3、WAV 或 M4A 后再试"],
        "retryable": False,
    },
    "AUDIO_UNREADABLE": {
        "stage": "读取音频",
        "message": "音频无法完整读取，文件可能损坏或导出不完整。",
        "actions": ["先在电脑上从头到尾播放一次", "重新下载或重新导出后再上传"],
        "retryable": False,
    },
    "AUDIO_CHECK_TIMEOUT": {
        "stage": "读取音频",
        "message": "读取这个音频用时过长，文件可能不完整。",
        "actions": ["重新导出音频后再试", "若文件在网盘或移动硬盘，请先复制到本机"],
        "retryable": True,
    },
    "RUNTIME_REPAIR_REQUIRED": {
        "stage": "检查软件组件",
        "message": "软件安装不完整，缺少上传所需组件。",
        "actions": ["完全退出风聆Studio", "重新安装官方最新版并选择覆盖"],
        "retryable": False,
    },
    "DISK_SPACE_REQUIRED": {
        "stage": "检查电脑空间",
        "message": "电脑剩余空间不足，上传不能安全开始。",
        "actions": ["先清理电脑磁盘空间", "至少保留 2 GB 可用空间后重试"],
        "retryable": True,
    },
    "LICENSE_SERVICE_UNREACHABLE": {
        "stage": "连接授权服务",
        "message": "卡密没有问题，暂时连不上授权服务器，请检查 VPN 或网络后重试。",
        "actions": ["重启电脑后再打开风聆Studio，点“重试”", "检查网络、VPN 或代理是否正常，然后点“重试”", "卡密本身没问题，无需更换或重填", "仍失败时复制本次问题给智能客服"],
        "retryable": True,
    },
    "LICENSE_SERVICE_ERROR": {
        "stage": "连接授权服务",
        "message": "授权服务器暂时没有给出明确结果，卡密不需要更换。",
        "actions": ["稍等一会儿后点“重试”", "卡密不用动，无需更换或重填", "仍失败时复制本次问题给智能客服"],
        "retryable": True,
    },
    "LICENSE_RECHECK_REQUIRED": {
        "stage": "检查软件授权",
        "message": "当前卡密状态需要重新确认。",
        "actions": ["回到激活页面重新输入卡密", "仍失败时复制本次问题给智能客服"],
        "retryable": True,
    },
    "SUNO_LOGIN_REQUIRED": {
        "stage": "检查 Suno 登录",
        "message": "Suno 账号尚未连接或登录已经过期。",
        "actions": ["点击“连接 Suno 账号”", "确认浏览器登录的是同一个 Suno 账号后再上传"],
        "retryable": True,
    },
    "PREFLIGHT_TEMPORARY": {
        "stage": "上传前检查",
        "message": "上传前检查暂时没有完成。",
        "actions": ["等待 30 秒后再试一次", "仍失败时复制本次问题给智能客服"],
        "retryable": True,
    },
    "SERVICE_BUSY": {
        "stage": "Suno 临时限流",
        "message": _FAILURE_MESSAGES["SERVICE_BUSY"],
        "actions": failure_details("SERVICE_BUSY")["recommendedActions"],
        "retryable": True,
    },
    "SERVICE_CONFLICT": {
        "stage": "Suno 请求冲突",
        "message": _FAILURE_MESSAGES["SERVICE_CONFLICT"],
        "actions": failure_details("SERVICE_CONFLICT")["recommendedActions"],
        "retryable": True,
    },
    "SERVICE_FORBIDDEN": {
        "stage": "Suno 权限校验",
        "message": "Suno 拒绝了本次请求，当前登录状态或网络出口需要重新确认。",
        "actions": ["先确认 Suno 网页可以正常打开", "重新连接同一个 Suno 账号", "仍失败时复制本次问题给智能客服"],
        "retryable": True,
    },
    "UPLOAD_ALREADY_RUNNING": {
        "stage": "检查当前任务",
        "message": "当前正在清理临时文件，或已有上传任务正在进行，不能同时开始第二个任务。",
        "actions": ["等待当前任务结束", "若页面没有任务，完全退出风聆Studio 后重新打开"],
        "retryable": True,
    },
    "KEY_NOT_FOUND": {
        "stage": "卡密激活",
        "message": "没有查到这张卡密。",
        "actions": [
            "复制卡密后粘贴，不要照着截图手打（注意 O 和 0、I 和 1、L 的区别）",
            "燃音 Music、燃音 Video（视频下载神器）的卡密要在对应软件里激活，不能用于风聆Studio",
            "确认无误仍提示不存在时，把排障编号发给客服核对",
        ],
        "retryable": False,
    },
    "NOT_ACTIVATED": {
        "stage": "卡密激活",
        "message": "这张卡密尚未完成激活。",
        "actions": ["保持网络连接，再点一次“激活”", "仍失败时复制本次问题给智能客服"],
        "retryable": True,
    },
    "MACHINE_MISMATCH": {
        "stage": "卡密激活",
        "message": "这张卡密已绑定另一台电脑。",
        "actions": ["复制本机机器码", "联系智能客服申请解绑后再激活"],
        "retryable": False,
    },
    "MACHINE_REBIND_REQUIRED": {
        "stage": "卡密激活",
        "message": "旧版机器码发生变化，需要先解绑一次。",
        "actions": ["复制本机机器码和排障编号", "联系智能客服解绑后再激活"],
        "retryable": False,
    },
    "EXPIRED": {
        "stage": "卡密激活",
        "message": "这张卡密已经到期，软件本身没有问题。",
        "actions": ["换一张新卡密：在激活页粘贴新卡密后点“激活”", "需要续期或新卡密请联系客服"],
        "retryable": False,
    },
    "DISABLED": {
        "stage": "卡密激活",
        "message": "这张卡密已被停用。",
        "actions": ["把排障编号发给智能客服核对卡密状态"],
        "retryable": False,
    },
    "BAD_REQUEST": {
        "stage": "卡密激活",
        "message": "卡密格式或机器信息不完整。",
        "actions": ["重新复制完整卡密后再试", "不要手动修改卡密中的字符或横线"],
        "retryable": True,
    },
    "PREFLIGHT_REDIRECT": {
        "stage": "连接授权服务",
        "message": "软件暂时无法确认授权服务器，卡密不需要更换。",
        "actions": ["稍后再点一次“激活”", "仍失败时复制本次问题给智能客服"],
        "retryable": True,
    },
    "PREFLIGHT_UNREACHABLE": {
        "stage": "连接授权服务",
        "message": "软件暂时无法连接卡密服务器。",
        "actions": ["重启电脑后再打开风聆Studio 激活", "先确认普通网页可以打开", "关闭异常 VPN/代理线路后重试", "仍失败时复制本次问题给智能客服"],
        "retryable": True,
    },
    "NETWORK_UNREACHABLE": {
        "stage": "连接授权服务",
        "message": "卡密服务器连接没有完成。",
        "actions": ["重启电脑后再打开风聆Studio 激活", "检查网络、VPN 或代理是否正常", "切换稳定线路后再点激活"],
        "retryable": True,
    },
    "AUTH_ENDPOINT_MISMATCH": {
        "stage": "核对安装包",
        "message": "当前安装包与授权服务不匹配。",
        "actions": ["完全退出并删除旧版风聆Studio", "从正式下载地址重新安装最新版"],
        "retryable": False,
    },
    "SERVER_ERROR": {
        "stage": "卡密激活",
        "message": "授权服务临时异常。",
        "actions": ["等待 1 分钟后重试", "仍失败时复制排障编号给智能客服"],
        "retryable": True,
    },
    "LICENSE_STATE_BUSY": {
        "stage": "保存本机授权",
        "message": "另一个风聆Studio窗口正在保存授权，卡密没有问题。",
        "actions": ["等几秒后再试一次", "仍失败时完全退出风聆Studio 后重新打开"],
        "retryable": True,
    },
    "LICENSE_STATE_CHANGED": {
        "stage": "确认本机授权",
        "message": "本机保存的卡密刚刚被更换或清除了。",
        "actions": ["等几秒后再试一次", "仍失败时完全退出风聆Studio 后重新打开"],
        "retryable": True,
    },
    "LICENSE_SAVE_FAILED": {
        "stage": "保存本机授权",
        "message": "卡密已激活成功，但这次没能保存到本机，卡密没有问题。",
        "actions": ["等几秒后再点一次“激活”", "仍失败时检查杀毒软件是否拦截了风聆Studio"],
        "retryable": True,
    },
    "MACHINE_ID_UNAVAILABLE": {
        "stage": "读取本机信息",
        "message": "暂时读不到本机硬件信息，卡密没有问题，不需要更换。",
        "actions": ["稍等几秒后点“重试”", "仍失败时重启电脑后再打开风聆Studio", "持续出现时复制本次问题给智能客服"],
        "retryable": True,
    },
    "LOCAL_REQUEST_FAILED": {
        "stage": "连接本机软件",
        "message": "激活页面没有连接到风聆Studio 后台。",
        "actions": ["完全退出风聆Studio 后重新打开", "不要从旧安装包窗口启动软件"],
        "retryable": True,
    },
}


def customer_error_payload(
    error_code: Any,
    message: Any = "",
    *,
    support_id: Any = "",
    request_id: Any = "",
    detail_code: Any = "",
) -> dict[str, Any]:
    """返回页面和智能客服共用的稳定、脱敏错误结构。"""
    code = str(error_code or "UNKNOWN").strip().upper()
    guidance = _CUSTOMER_ERROR_GUIDANCE.get(code)
    if guidance is None:
        details = failure_details(code, str(message or ""))
        fallback_message = _FAILURE_MESSAGES.get(code, str(message or "").strip() or _FAILURE_MESSAGES["UNKNOWN"])
        guidance = {
            "stage": details.get("stage") or "未能确定",
            "message": fallback_message,
            "actions": details.get("recommendedActions") or ["复制本次问题给智能客服"],
            "retryable": bool(details.get("retryable")),
        }
    safe_message = str(message or "").strip()
    # 已知错误优先用经过审核的人话；只有未知错误才使用调用方提供的安全摘要。
    if code in _CUSTOMER_ERROR_GUIDANCE or not safe_message:
        safe_message = str(guidance.get("message") or _FAILURE_MESSAGES["UNKNOWN"])
    result = {
        "errorCode": code,
        "stage": str(guidance.get("stage") or "未能确定"),
        "message": _sanitize_support_text(safe_message)[:300],
        "actions": [str(item)[:160] for item in list(guidance.get("actions") or [])[:3]],
        "retryable": bool(guidance.get("retryable")),
        "supportId": str(support_id or "")[:64],
        "requestId": str(request_id or "")[:64],
        "networkDetail": customer_network_detail(detail_code),
    }
    return result


def record_support_event(error: dict[str, Any]) -> None:
    """记录最近一次客户可见错误；内容已经是白名单结构。"""
    if not isinstance(error, dict) or not error.get("errorCode"):
        return
    payload = {
        "time": now_text(),
        "errorCode": str(error.get("errorCode") or "UNKNOWN")[:64],
        "message": str(error.get("message") or "")[:300],
        "stage": str(error.get("stage") or "未能确定")[:80],
        "actions": [str(item)[:160] for item in list(error.get("actions") or [])[:3]],
        "retryable": bool(error.get("retryable")),
        "requestId": str(error.get("requestId") or "")[:64],
        "supportId": str(error.get("supportId") or "")[:64],
        "networkDetail": str(error.get("networkDetail") or "")[:120],
    }
    try:
        write_json(LAST_SUPPORT_EVENT_FILE, payload)
    except Exception:
        pass


def _safe_download_support_event(event: Any) -> dict[str, Any]:
    if not isinstance(event, dict) or not event.get("errorCode"):
        return {}
    if not re.fullmatch(r"DL-\d{8}-[A-F0-9]{6}", str(event.get("supportId") or "")):
        return {}
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", str(event.get("time") or "")):
        return {}
    safe = suno_download_jobs.download_support_event(
        event["errorCode"], event.get("phase"), event.get("httpStatus"),
        support_id=event["supportId"], occurred_at=event["time"],
    )
    safe["resolved"] = event.get("resolved") is True
    return safe


def record_download_support_event(event: dict[str, Any]) -> None:
    """Separate from upload state/history; never persist URL, title or output path."""
    if event == {"status": "succeeded"}:
        safe = _safe_download_support_event(read_json(LAST_DOWNLOAD_EVENT_FILE, {}))
        if safe:
            safe["resolved"] = True
    else:
        safe = _safe_download_support_event(event)
    if safe:
        write_json(LAST_DOWNLOAD_EVENT_FILE, safe)


def latest_download_support_event() -> dict[str, Any]:
    event = _safe_download_support_event(read_json(LAST_DOWNLOAD_EVENT_FILE, {}))
    manager = _download_manager
    if manager is not None:
        snapshot = manager.snapshot()
        failures = [item for item in snapshot.get("jobs", []) if item.get("status") == "failed"]
        operation_failed = snapshot.get("failedBeforeStart") is True
        current = _safe_download_support_event(
            snapshot.get("supportEvent") if operation_failed else
            failures[-1].get("supportEvent") if failures else snapshot.get("supportEvent"))
        if current and (operation_failed or not event or current["time"] >= event["time"]):
            event = current
        # A success in one row must not resolve another row's failure. Only
        # a wholly successful batch is evidence that the download flow recovered.
        if event and snapshot.get("batchMode") and snapshot.get("jobs"):
            event["resolved"] = not operation_failed and all(item.get("status") == "succeeded" for item in snapshot["jobs"])
    return event


def download_batch_support_summary() -> dict[str, Any]:
    """Diagnostics contain bounded counters/enums, never song URLs or filenames."""
    manager = _download_manager
    if manager is None:
        return {}
    snapshot = manager.snapshot()
    rows = snapshot.get("jobs")
    if not isinstance(rows, list) or not rows:
        return {}
    statuses = {"idle", "queued", "running", "succeeded", "failed", "cancelled"}
    safe_rows = []
    for index, row in enumerate(rows[:5], 1):
        if not isinstance(row, dict):
            continue
        status = row.get("status") if row.get("status") in statuses else "idle"
        safe_rows.append({"index": index, "status": status,
                          "supportEvent": _safe_download_support_event(row.get("supportEvent"))})
    return {"total": len(safe_rows), "running": bool(snapshot.get("running")),
            "succeeded": sum(row["status"] == "succeeded" for row in safe_rows),
            "failed": sum(row["status"] == "failed" for row in safe_rows),
            "cancelled": sum(row["status"] == "cancelled" for row in safe_rows),
            "jobs": safe_rows}


def download_support_payload(job_id: str = "") -> dict[str, Any]:
    check = run_support_self_check(live_checks=False)
    if job_id:
        snapshot = download_manager().snapshot()
        rows = snapshot.get("jobs") or [snapshot]
        selected = next((row for row in rows if row.get("jobId") == job_id), None)
        if selected is None:
            return {"ok": False, "errorCode": "STALE_JOB", "message": "这条下载记录已更新，请刷新后再复制。"}
        event = _safe_download_support_event(selected.get("supportEvent"))
        if not event:
            return {"ok": False, "errorCode": "NO_SUPPORT_EVENT", "message": "这首歌曲暂无错误排障信息。"}
        check.update(currentIssue=event, downloadIssue=event, conclusion=event["message"])
        check["supportText"] = build_support_copy_text(check)
    return {"ok": True, **check}


def safe_environment_summary() -> dict[str, Any]:
    """只记录排障所需布尔量/计数，不记录代理地址、VPN 名称或网络目标。"""
    proxy_text = ""
    vpn_text = ""
    if sys.platform == "darwin":
        try:
            proxy_text = subprocess.run(
                ["/usr/sbin/scutil", "--proxy"], capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=3, check=False,
            ).stdout or ""
        except Exception:
            proxy_text = ""
        try:
            vpn_text = subprocess.run(
                ["/usr/sbin/scutil", "--nc", "list"], capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=3, check=False,
            ).stdout or ""
        except Exception:
            vpn_text = ""
    elif compat.IS_WINDOWS:
        try:
            proxy_text = compat.windows_proxy_summary_text()
        except Exception:
            proxy_text = ""
        try:
            vpn_text = compat.windows_vpn_summary_text()
        except Exception:
            vpn_text = ""

    def enabled(name: str) -> bool:
        return bool(re.search(rf"\b{re.escape(name)}\s*:\s*1\b", proxy_text))

    try:
        usage = shutil.disk_usage(DATA_ROOT)
        free_bytes = int(usage.free)
    except Exception:
        free_bytes = -1
    return {
        "systemProxy": {
            "httpEnabled": enabled("HTTPEnable"),
            "httpsEnabled": enabled("HTTPSEnable"),
            "socksEnabled": enabled("SOCKSEnable"),
            "automaticConfigEnabled": enabled("ProxyAutoConfigEnable"),
        },
        "environmentProxyConfigured": any(bool(os.environ.get(name)) for name in (
            "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"
        )),
        "connectedVpnCount": len(re.findall(r"^\s*[-*]\s*\(Connected\)", vpn_text, re.M)),
        "diskFreeBytes": free_bytes,
    }


def _network_detail_code(exc: BaseException) -> str:
    """把网络异常收敛为稳定错误码。

    只返回阶段类型，不回显目标域名、代理地址、IP 或底层异常文本。
    """
    detail_code = str(getattr(exc, "detail_code", "") or "").strip()
    if detail_code:
        return detail_code if detail_code in _NETWORK_DETAIL_MESSAGES else "unknown_network_error"
    reason: Any = exc
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
    if isinstance(reason, socket.gaierror):
        return "dns_failure"
    if isinstance(reason, ssl.SSLCertVerificationError):
        return "tls_certificate"
    if isinstance(reason, ssl.SSLError):
        return "tls_handshake"
    if isinstance(reason, (TimeoutError, socket.timeout)):
        return "timeout"
    if isinstance(reason, ConnectionRefusedError):
        return "connection_refused"
    if isinstance(reason, ConnectionResetError):
        return "connection_reset"
    low = str(reason or exc).lower()
    if any(value in low for value in ("name or service not known", "nodename nor servname", "temporary failure in name resolution")):
        return "dns_failure"
    if "certificate" in low and ("verify" in low or "ssl" in low):
        return "tls_certificate"
    if any(value in low for value in ("ssl", "tls", "handshake")):
        return "tls_handshake"
    if any(value in low for value in ("timed out", "timeout")):
        return "timeout"
    if "refused" in low:
        return "connection_refused"
    if any(value in low for value in ("reset by peer", "connection reset")):
        return "connection_reset"
    if "proxy" in low:
        return "proxy_failure"
    if any(value in low for value in ("remote end closed", "connection closed", "eof occurred")):
        return "connection_closed"
    return "unknown_network_error"


def _connectivity_result(ok: bool, detail_code: str = "", *, http_status: int = 0) -> dict[str, Any]:
    code = str(detail_code or "").strip()
    if ok:
        message = "连接正常"
    elif code == "http_error" and http_status:
        message = "服务已连通，但返回异常状态"
    else:
        message = customer_network_detail(code) or "网络请求未完成"
    result = {"ok": bool(ok), "detailCode": code, "message": message}
    if http_status:
        result["httpStatus"] = int(http_status)
    return result


def _probe_authorization_service() -> dict[str, Any]:
    """复用激活链路的身份校验，但只做一次有界只读请求。

    正式激活的预检会重试以降低偶发网络失败；客服自检必须及时返回，
    因此这里明确使用单次请求。两者都不发送卡密或机器码。
    """
    try:
        if license_client is None:
            return _connectivity_result(False, "invalid_response")
        fetch_identity = getattr(license_client, "fetch_service_identity", None)
        validate = getattr(license_client, "_validate_service_identity", None)
        if not callable(fetch_identity) or not callable(validate):
            return _connectivity_result(False, "invalid_response")
        request_id = uuid.uuid4().hex[:12].upper()
        # 与激活预检同一条路径：只连授权地址、不跟随跳转、不发卡密和机器码。
        # 总预算略小于自检的整体等待时间；直连和系统代理两条线路都能试到（直连超时不会吃光预算）。
        probe_timeout = max(1, int(_SUPPORT_PROBE_TIMEOUT_SECONDS))
        probe_budget = max(float(probe_timeout), _SUPPORT_PROBE_TIMEOUT_SECONDS + _SUPPORT_PROBE_GRACE_SECONDS - 0.5)
        data = fetch_identity(timeout=probe_timeout, retries=0, budget=probe_budget, strict_http=True)
        validate(data, request_id)
        return _connectivity_result(True)
    except urllib.error.HTTPError as exc:
        # 服务错误页即使是 JSON 也不能拿去校验身份、引导客户重新安装。
        status = int(exc.code or 0)
        exc.close()
        return _connectivity_result(False, "http_error", http_status=status)
    except Exception as exc:
        error_code = str(getattr(exc, "error_code", "") or "")
        if error_code == "auth_endpoint_mismatch":
            return {
                "ok": False,
                "detailCode": "service_identity_mismatch",
                "message": "安装包与授权服务不匹配",
            }
        result = _connectivity_result(False, _network_detail_code(exc))
        # 只给客服看：失败的域名、握手拿到的证书签发者、系统代理、时差。客户界面不显示。
        diagnose = getattr(license_client, "tls_diagnostics", None)
        if callable(diagnose):
            try:
                result["tlsDiagnostics"] = diagnose(timeout=min(5.0, float(_SUPPORT_PROBE_TIMEOUT_SECONDS)))
            except Exception as diag_exc:
                result["tlsDiagnostics"] = {"error": type(diag_exc).__name__}
        return result


def _probe_suno_service(timeout: float = _SUPPORT_PROBE_TIMEOUT_SECONDS) -> dict[str, Any]:
    """只验证 Suno 公开首页是否可达，不携带用户登录信息。"""
    request = urllib.request.Request(
        "https://suno.com/",
        method="GET",
        headers={"User-Agent": f"FenglingStudioSupport/{APP_VERSION}", "Accept": "text/html,*/*"},
    )
    try:
        # urlopen 的全局 opener 会缓存首次读取的系统/VPN 代理。每次自检
        # 独立取当前设置，不修改全局 opener，也不影响本机回环通信策略。
        opener = urllib.request.build_opener(urllib.request.ProxyHandler())
        with opener.open(request, timeout=max(1.0, float(timeout))) as response:
            response.read(1)
            status = int(getattr(response, "status", 200) or 200)
        if status >= 500:
            return _connectivity_result(False, "http_error", http_status=status)
        return _connectivity_result(True, http_status=status)
    except urllib.error.HTTPError as exc:
        # 首页返回 4xx 只证明已收到 HTTP 响应，不证明账号或上传接口可用。
        status = int(getattr(exc, "code", 0) or 0)
        exc.close()
        if 400 <= status < 500:
            result = _connectivity_result(True, http_status=status)
            result["message"] = f"已收到 Suno 首页响应（HTTP {status}），不代表登录或上传正常"
            return result
        return _connectivity_result(False, "http_error", http_status=status)
    except Exception as exc:
        return _connectivity_result(False, _network_detail_code(exc))


_support_probe_lock = threading.Lock()
_support_probe_futures: dict[str, concurrent.futures.Future] = {}


def _start_connectivity_probe(name: str, probe) -> concurrent.futures.Future:
    """每个服务最多一个只读探测；底层卡住时不累积线程或阻止进程退出。"""
    with _support_probe_lock:
        previous = _support_probe_futures.get(name)
        if previous is not None and not previous.done():
            return previous
        future = concurrent.futures.Future()
        _support_probe_futures[name] = future

        def run() -> None:
            try:
                future.set_result(probe())
            except Exception as exc:
                future.set_exception(exc)

        # ThreadPoolExecutor 即便 shutdown(wait=False) 也会在解释器退出时
        # join 正在执行的线程。诊断不能因此拖住退出；只读工作使用 daemon。
        worker = threading.Thread(target=run, daemon=True, name=f"fengling-support-{name}")
        try:
            worker.start()
        except Exception as exc:
            future.set_exception(exc)
        return future


def run_connectivity_checks() -> dict[str, Any]:
    """并行检查授权服务与 Suno，总等待时间接近单个超时值。"""
    checks: dict[str, Any] = {}
    deadline = time.monotonic() + _SUPPORT_PROBE_TIMEOUT_SECONDS + _SUPPORT_PROBE_GRACE_SECONDS
    futures = {
        "authorizationService": _start_connectivity_probe("authorizationService", _probe_authorization_service),
        "suno": _start_connectivity_probe("suno", _probe_suno_service),
    }
    for name, future in futures.items():
        remaining = max(0.0, deadline - time.monotonic())
        try:
            checks[name] = future.result(timeout=remaining)
        except concurrent.futures.TimeoutError:
            checks[name] = _connectivity_result(False, "timeout")
        except Exception as exc:
            checks[name] = _connectivity_result(False, _network_detail_code(exc))
    return checks


def _safe_customer_support_url() -> str:
    raw = str(getattr(channel_config, "CUSTOMER_SUPPORT_URL", "") or "").strip()
    try:
        parsed = urllib.parse.urlsplit(raw)
    except Exception:
        return ""
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        return ""
    return raw


def _safe_machine_id() -> str:
    try:
        return str(license_client.machine_id() if license_client is not None else "")[:64]
    except Exception:
        return ""


def _support_time_key(value: Any) -> tuple[int, int, int, int, int, int]:
    """把历史里的常见时间格式转成可比较键；解析失败返回全零。"""
    parts = re.findall(r"\d+", str(value or ""))[:6]
    if len(parts) < 3:
        return (0, 0, 0, 0, 0, 0)
    numbers = [int(part) for part in parts]
    numbers.extend([0] * (6 - len(numbers)))
    return tuple(numbers[:6])  # type: ignore[return-value]


def _stem_diagnostic_owner() -> str:
    """Recover only the locally verified subject; never use this for authorization.

    An expired login must not hide the error that asks the user to reconnect.
    Logout, legacy/unverified identity, symlinks and malformed files fail closed.
    """
    import stat
    try:
        path = _stem_identity_path()
        fd = compat.os_open(path, os.O_RDONLY | compat.O_NOFOLLOW | compat.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
                return ""
            raw = handle.read(65537)
        if len(raw) > 65536:
            return ""
        stored = json.loads(raw)
        if not isinstance(stored, dict) or type(stored.get("authSchema")) is not int or stored["authSchema"] < 3:
            return ""
        subject, token = stored.get("accountSubject"), stored.get("token")
        if (isinstance(subject, str) and 0 < len(subject) <= 256 and isinstance(token, str)
                and subject == _jwt_subject(token)):
            return subject
    except (OSError, ValueError, TypeError):
        pass
    return ""


def current_stem_diagnostic() -> dict[str, Any]:
    """Read the current account only, without components, remote I/O or task creation."""
    from stem_jobs import safe_runtime_diagnostic
    unavailable = {"available": False, "state": "unavailable"}
    owner = _stem_diagnostic_owner()
    if not owner:
        return unavailable
    with _DOWNLOAD_ACTIVITY_LOCK:
        servers = list(_stem_servers)
    candidates = []
    # Do not nest the global activity lock with runtime/task locks.
    for server in servers:
        provider = getattr(getattr(server, "stem_jobs", None), "diagnostic_snapshot", None)
        if not callable(provider):
            continue
        try:
            snapshot = safe_runtime_diagnostic(provider(owner))
        except Exception:
            continue
        if snapshot.get("available"):
            candidates.append(snapshot)
    # Account switches during the read must not export the previous owner's error.
    if _stem_diagnostic_owner() != owner:
        return unavailable
    return max(candidates, key=lambda value: (bool(value.get("errorCode")), value.get("errorTime", "")), default=unavailable)


def _stem_support_issue(snapshot: dict[str, Any]) -> dict[str, Any]:
    from stem_jobs import safe_runtime_diagnostic
    task = safe_runtime_diagnostic(snapshot)
    if not task.get("available") or not task.get("errorCode"):
        return {}
    return {"source": "stems", "time": task.get("errorTime", ""),
            "errorCode": task["errorCode"], "message": task["message"],
            "stage": _stem_stage_label(task.get("stage")), "requestId": task.get("requestId", ""),
            **{key: task[key] for key in ("httpStatus", "upstreamCode", "preflightStep") if key in task},
            "submissionState": task.get("submissionState", "unknown"),
            "retryable": False, "actions": ["先排除提示的问题，再查询原任务；不要重复提交分离。"]}


def _stem_stage_label(stage: str) -> str:
    return {"initializing": "准备本地任务目录", "query": "查询 Suno 分轨结果",
            "materialize": "取回并校验音轨", "source_upload": "读取旧任务来源",
            "preflight": "分离前检查", "source_validation": "核对旧任务来源",
            "history_guard": "核对原任务记录", "submit": "提交分离"}.get(stage, "分轨与伴奏")


def _stem_support_lines(snapshot: dict[str, Any]) -> list[str]:
    from stem_jobs import safe_runtime_diagnostic, PREFLIGHT_STEPS
    task = safe_runtime_diagnostic(snapshot)
    if not task.get("available") or not task.get("errorCode"):
        return []
    submission = {"not_sent": "未提交", "unknown": "提交或扣费结果待核实", "pending": "已提交，等待原任务结果",
                  "ready": "已完成", "failed": "平台处理失败"}.get(task.get("submissionState"), "待核实")
    details = []
    if "preflightStep" in task:
        details.append("预检步骤：" + PREFLIGHT_STEPS[task["preflightStep"]])
    if "httpStatus" in task:
        details.append("HTTP 状态：" + str(task["httpStatus"]))
    if "upstreamCode" in task:
        details.append("原因分类：" + task["upstreamCode"])
    return ["", "分轨任务排障：", f"错误代码：{task['errorCode']}",
            f"发生阶段：{_stem_stage_label(task.get('stage'))}", f"发生时间：{task.get('errorTime') or '未知'}",
            f"请求编号：{task.get('requestId') or '未生成'}", f"任务提交状态：{submission}",
            *details, f"问题说明：{task['message']}", "请保留任务记录，不要反复提交分离；可将这段信息交给客服。"]


def _latest_support_issue(history: list[dict[str, Any]], *, stem_task: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """优先返回最近一次明确错误，不用旧错误覆盖当前状态。"""
    candidates: list[dict[str, Any]] = []
    stem_issue = _stem_support_issue(current_stem_diagnostic() if stem_task is None else stem_task)
    if stem_issue:
        candidates.append(stem_issue)
    download_event = latest_download_support_event()
    if download_event and download_event.get("status") != "cancelled" and not download_event.get("resolved"):
        candidates.append(download_event)
    license_error = read_json(LAST_LICENSE_ERROR_FILE, {}) or {}
    if isinstance(license_error, dict) and license_error.get("errorCode"):
        detail = customer_network_detail(license_error.get("detailCode"))
        candidates.append({
            "time": str(license_error.get("time") or ""),
            "errorCode": str(license_error.get("errorCode") or "LICENSE"),
            "message": str(license_error.get("message") or detail or "软件授权校验失败")[:300],
            "stage": str(license_error.get("stage") or "软件授权校验")[:80],
            "requestId": str(license_error.get("requestId") or "")[:64],
            "supportId": str(license_error.get("supportId") or "")[:64],
            "actions": [str(item)[:160] for item in list(license_error.get("actions") or [])[:3]],
            "retryable": bool(license_error.get("retryable")),
            "networkDetail": str(license_error.get("networkDetail") or detail)[:120],
        })
    support_event = read_json(LAST_SUPPORT_EVENT_FILE, {}) or {}
    if isinstance(support_event, dict) and support_event.get("errorCode"):
        candidates.append({
            "time": str(support_event.get("time") or ""),
            "errorCode": str(support_event.get("errorCode") or "PREFLIGHT_FAILED")[:64],
            "message": str(support_event.get("message") or "上传前检查未通过")[:240],
            "stage": str(support_event.get("stage") or "上传前检查")[:80],
            "requestId": str(support_event.get("requestId") or "")[:64],
            "supportId": str(support_event.get("supportId") or "")[:64],
            "actions": [str(item)[:160] for item in list(support_event.get("actions") or [])[:3]],
            "retryable": bool(support_event.get("retryable")),
            "networkDetail": str(support_event.get("networkDetail") or "")[:120],
        })
    for item in history[:20]:
        if str(item.get("status") or "").strip().lower() != "failed":
            continue
        code, message = _stored_failure(item)
        stored_details = item.get("reasonDetails")
        details = (
            dict(stored_details)
            if isinstance(stored_details, dict)
            else failure_details(code, str(item.get("message") or ""))
        )
        candidates.append({
            "time": str(item.get("finishedAt") or item.get("updatedAt") or item.get("time") or ""),
            "errorCode": code,
            "message": message,
            "stage": str(details.get("stage") or "未能确定"),
            "requestId": "",
            "supportId": str(item.get("supportId") or "")[:64],
            "actions": [str(value)[:160] for value in list(details.get("recommendedActions") or [])[:3]],
            "retryable": bool(details.get("retryable")),
            "networkDetail": "",
        })
    if not candidates:
        return {}
    latest_success = max(
        (
            _support_time_key(item.get("finishedAt") or item.get("updatedAt") or item.get("time"))
            for item in history[:50]
            if str(item.get("status") or "").strip().lower() == "success"
        ),
        default=(0, 0, 0, 0, 0, 0),
    )
    if latest_success > (0, 0, 0, 0, 0, 0):
        # 一次更新的成功上传已经证明旧故障不再是当前故障。没有可靠时间戳的
        # 当前授权/预检错误仍保留，避免把真实新问题误当成已恢复。
        candidates = [
            item for item in candidates
            if item.get("source") in {"download", "stems"}
            or _support_time_key(item.get("time")) == (0, 0, 0, 0, 0, 0)
            or _support_time_key(item.get("time")) >= latest_success
        ]
    if not candidates:
        return {}
    return max(candidates, key=lambda item: _support_time_key(item.get("time")))


_SUPPORT_FAQ_TOPICS: tuple[dict[str, Any], ...] = (
    {
        "id": "suno-login",
        "title": "Suno 登录与换号",
        "summary": "登录过期、未连接或要更换 Suno 账号时看这里。",
        "steps": [
            "点“连接 Suno 账号”，再选择 Google 登录或邮箱登录。",
            "Google 登录请在 Chrome 或 Edge 中完成，并确认登录的是要使用的 Suno 账号。",
            "更换账号时先点“断开 Suno 连接”，再用新账号重新连接。",
        ],
        "actions": [
            {"id": "connect-suno", "title": "连接 Suno 账号"},
            {"id": "self-check", "title": "一键自检并复制"},
        ],
    },
    {
        "id": "browser-helper",
        "title": "Google 登录助手",
        "summary": "助手未安装、未连上或登录后软件没有确认时看这里。",
        "steps": [
            "请使用 Chrome 或 Edge，其他浏览器请改用邮箱登录。",
            "先安装“风聆Studio 登录助手”，然后回到软件重新点 Google 登录。",
            "若仍无法连接，刷新 Suno 页面后再试，不要同时使用多个旧助手。",
        ],
        "actions": [
            {"id": "install-helper", "title": "安装登录助手"},
            {"id": "connect-suno", "title": "重新连接 Suno"},
        ],
    },
    {
        "id": "network-vpn",
        "title": "网络、VPN 或加速器",
        "summary": "网络连接异常、页面打不开或上传中断时看这里。",
        "steps": [
            "先用当前浏览器确认 Suno 页面可以正常打开。",
            "如果使用 VPN 或加速器，请换一个可以稳定访问 Suno 的节点，不要同时开多个。",
            "网络恢复后，重新选择同一个音频再试。",
        ],
        "actions": [
            {"id": "self-check", "title": "检查当前网络"},
            {"id": "export-diagnostics", "title": "导出诊断报告"},
        ],
    },
    {
        "id": "service-busy",
        "title": "Suno 当前繁忙",
        "summary": "请求过多、平台繁忙或稍后重试类提示的处理方法。",
        "steps": [
            "先停止反复点击，等待一段时间再继续。",
            "只保留一个上传任务，不要在多台电脑或多个页面同时操作。",
            "若长时间反复出现，运行自检并把结果发给客服。",
        ],
        "actions": [
            {"id": "self-check", "title": "一键自检并复制"},
            {"id": "open-support", "title": "打开智能客服"},
        ],
    },
    {
        "id": "audio-file",
        "title": "音频被拒绝或无法读取",
        "summary": "音频被 Suno 拒绝、文件损坏或格式不受支持时看这里。",
        "steps": [
            "先在电脑上完整播放一次，确认音频本身没有损坏。",
            "文件无法播放或来源不完整时，请重新下载或重新导出。",
            "若 Suno 明确拒绝当前音频，请更换音频再试。",
        ],
        "actions": [
            {"id": "export-diagnostics", "title": "导出诊断报告"},
            {"id": "open-support", "title": "打开智能客服"},
        ],
    },
    {
        "id": "old-version",
        "title": "旧版本或安装异常",
        "summary": "已下载新版却仍显示旧界面，或运行组件不完整时看这里。",
        "steps": [
            "先完全退出正在运行的风聆Studio，再安装官方最新版。",
            ("请从开始菜单或桌面图标启动风聆Studio，不要直接运行下载的安装文件。"
             if compat.IS_WINDOWS else
             "请从“应用程序”里启动风聆Studio，不要直接在下载的安装文件里长期使用。"),
            "打开软件后核对页面显示的版本号。",
        ],
        "actions": [
            {"id": "check-update", "title": "检查更新"},
            {"id": "self-check", "title": "一键自检并复制"},
        ],
    },
    {
        "id": "license",
        "title": "卡密激活或换电脑",
        "summary": "卡密不存在、已过期、已绑定其他电脑或无法校验时看这里。",
        "steps": [
            "先核对软件页面显示的版本和电脑芯片。",
            "重新复制完整卡密，避免多一个空格或少一个字符。",
            "换电脑或提示已绑定其他电脑时，复制本机机器码和排障编号给客服。",
        ],
        "actions": [
            {"id": "self-check", "title": "一键自检并复制"},
            {"id": "open-support", "title": "联系客服"},
        ],
    },
    {
        "id": "result-page",
        "title": "上传成功但没打开结果",
        "summary": "上传完成后没有自动打开歌曲页面，或历史里的结果找不到时看这里。",
        "steps": [
            "先点“打开结果”，并确认打开的浏览器登录了同一个 Suno 账号。",
            "也可以进入“上传历史”，选中对应记录后点“打开链接”。",
            "若页面仍无法打开，先确认 Suno 页面本身可正常访问。",
        ],
        "actions": [
            {"id": "open-result", "title": "打开最新结果"},
            {"id": "self-check", "title": "一键自检并复制"},
        ],
    },
    {
        "id": "disk-space",
        "title": "磁盘空间或临时记录清理",
        "summary": "电脑空间不足，或需要清理软件上传过程中的临时内容时看这里。",
        "steps": [
            "先停止当前上传，再清理电脑空间。",
            "线上清理列出当前账号 15 秒及以下短记录，也可能包含您主动制作的短歌曲；核对名单后才移入 Suno 回收站。未知时长、未完成或归属不明的记录不会自动清理。",
            "清理完成后重新打开软件，再选择音频。",
        ],
        "actions": [
            {"id": "self-check", "title": "检查磁盘空间"},
            {"id": "export-diagnostics", "title": "导出诊断报告"},
        ],
    },
    {
        "id": "general",
        "title": "其他问题",
        "summary": "不确定原因时，先用安全自检收集可供客服判断的信息。",
        "steps": [
            "点“一键自检并复制”，等待页面提示已复制。",
            "把复制的文字粘贴给智能客服；如果客服需要更多信息，再导出完整诊断报告。",
            "诊断报告不包含音频内容，请不要自行修改其中文件。",
        ],
        "actions": [
            {"id": "self-check", "title": "一键自检并复制"},
            {"id": "export-diagnostics", "title": "导出完整诊断报告"},
            {"id": "open-support", "title": "打开智能客服"},
        ],
    },
)


def _support_faq_recommended_topic(issue: dict[str, Any]) -> str:
    """仅在后端使用最新错误信号选题；原始信号绝不下发到页面。"""
    code = str(issue.get("errorCode") or "").strip().upper()
    if not code:
        return "general"
    if any(word in code for word in ("SUNO_LOGIN", "AUTH_EXPIRED", "LOGIN_REQUIRED")):
        return "suno-login"
    if any(word in code for word in ("HELPER", "BROWSER", "PAIR")):
        return "browser-helper"
    if any(word in code for word in ("NETWORK", "UNREACHABLE", "DNS", "TLS", "PROXY", "CONNECTION")):
        return "network-vpn"
    if any(word in code for word in ("SERVICE_BUSY", "RATE", "PREFLIGHT_TEMPORARY", "TOO_MANY")):
        return "service-busy"
    if any(word in code for word in ("AUDIO", "BAD_FILE", "PLATFORM_REJECTED")):
        return "audio-file"
    if any(word in code for word in ("RUNTIME_MISSING", "VERSION", "INSTALL", "AUTH_ENDPOINT_MISMATCH")):
        return "old-version"
    if any(word in code for word in ("LICENSE", "KEY_", "MACHINE", "EXPIRED", "DISABLED")):
        return "license"
    if any(word in code for word in ("FINAL_EXPORT", "INCOMPLETE_RESULT", "RESULT")):
        return "result-page"
    if "DISK" in code or "NO_SPACE" in code:
        return "disk-space"
    return "general"


def support_faq_payload() -> dict[str, Any]:
    """只读 FAQ 数据源。返回字段严格白名单，不包含原始故障细节。"""
    recommended = _support_faq_recommended_topic(_latest_support_issue(_history_items_readonly()))
    topics = [
        {
            "id": str(topic["id"]),
            "title": str(topic["title"]),
            "summary": str(topic["summary"]),
            "steps": [str(item) for item in topic["steps"]],
            "actions": [
                {"id": str(action["id"]), "title": str(action["title"])}
                for action in topic["actions"]
            ],
        }
        for topic in _SUPPORT_FAQ_TOPICS
    ]
    if recommended not in {topic["id"] for topic in topics}:
        recommended = "general"
    return {"recommendedTopicId": recommended, "topics": topics}


def _support_network_notes(environment: dict[str, Any]) -> list[str]:
    """仅解释已观测的代理类型；不推断 VPN 品牌、线路或远端业务成功。"""
    proxy = environment.get("systemProxy")
    proxy = proxy if isinstance(proxy, dict) else {}
    notes = [
        "Suno 网页可达仅代表网络探测有响应，不代表账号已登录或上传、下载已通过验证。",
        "风聆本机连接应直连 127.0.0.1；Suno 远端仍使用当前网络线路。无需一遇到连接问题就关闭 VPN 或重装软件。",
    ]
    if proxy.get("automaticConfigEnabled"):
        notes.append("检测到自动代理配置（PAC）：浏览器与本机应用可能采用不同线路。若网页正常而风聆失败，请检查加速器是否接管本机应用。")
    if proxy.get("socksEnabled") and not (proxy.get("httpEnabled") or proxy.get("httpsEnabled")):
        notes.append("检测到仅 SOCKS 系统代理。若下载提示 PROXY_UNSUPPORTED，请在加速器中确认是否提供 HTTP 代理或系统网络通道；风聆不会自行更改设置。")
    if environment.get("environmentProxyConfigured"):
        notes.append("检测到环境代理配置。若退出或切换 VPN 后仍报代理错误，请先重新打开风聆，让新进程重新读取网络配置。")
    notes.append("本次自检不能完整判断 TUN/全局 VPN 的分流规则；复制排障信息即可保留当前检查结果，不含代理地址或登录凭据。")
    return notes


def run_support_self_check(*, live_checks: bool = True) -> dict[str, Any]:
    """组装可直接给智能客服阅读的脱敏自检结果。

    函数只读本机状态并做无凭据的可达性检查；不修改代理、VPN、网络或卡密。
    """
    environment = safe_environment_summary()
    history = history_items()
    cooldown = upload_cooldown_status(include_resolved=True)
    connectivity = run_connectivity_checks() if live_checks else {
        "authorizationService": {"ok": None, "detailCode": "not_checked", "message": "未执行在线检查"},
        "suno": {"ok": None, "detailCode": "not_checked", "message": "未执行在线检查"},
    }
    try:
        _check_runtime_once()
        runtime_ready = True
    except Exception:
        runtime_ready = False
    raw_disk_free = environment.get("diskFreeBytes")
    try:
        disk_free = int(raw_disk_free) if raw_disk_free is not None else -1
    except (TypeError, ValueError, OverflowError):
        disk_free = -1
    interrupted_count = sum(
        1 for item in history[:50]
        if str(item.get("status") or "").lower() == "stopped"
        and "软件被关闭" in str(item.get("message") or "")
    )
    # Online/runtime probes can outlive an account switch; resolve ownership last.
    stem_task = current_stem_diagnostic()
    issue = _latest_support_issue(history, stem_task=stem_task)
    recovery = update_recovery_status(include_log=True)
    # Network/runtime checks may take seconds; do not reuse an earlier account
    # or token-validity snapshot when deciding the current login conclusion.
    with _login_state_lock:
        login = token_status()
    if (cooldown.get("resolved") and issue.get("errorCode") == "SERVICE_BUSY"
            and issue.get("supportId") == cooldown.get("supportId")):
        issue = {}
    if recovery.get("pending"):
        conclusion = recovery["message"]
    elif issue:
        conclusion = str(issue.get("message") or "已找到最近错误")
    elif not runtime_ready:
        conclusion = "软件运行组件不完整，请重新安装最新版"
    elif 0 <= disk_free < _PREFLIGHT_MIN_FREE_BYTES:
        conclusion = "电脑磁盘空间不足"
    elif connectivity["authorizationService"].get("ok") is False:
        conclusion = "授权服务连接异常：" + str(connectivity["authorizationService"].get("message") or "")
    elif connectivity["suno"].get("ok") is False:
        conclusion = "Suno 网络连接异常：" + str(connectivity["suno"].get("message") or "")
    elif not login.get("token"):
        conclusion = "Suno 账号尚未连接"
    elif login.get("tokenLikelyExpired") or not login.get("accountVerified"):
        conclusion = "Suno 登录状态需要重新连接"
    else:
        conclusion = "未发现明显异常"
    result = {
        "schema": SUPPORT_DIAGNOSTIC_SCHEMA,
        "generatedAt": now_text(),
        "appVersion": APP_VERSION,
        "arch": _update_arch(),
        "osVersion": compat.os_version_text(),
        "machineId": _safe_machine_id(),
        "conclusion": conclusion,
        "currentIssue": issue,
        "updateRecovery": recovery,
        "stemTask": stem_task,
        "downloadIssue": latest_download_support_event(),
        "downloadBatch": download_batch_support_summary(),
        "login": {
            "connected": bool(login.get("token")),
            "verified": bool(login.get("accountVerified")),
            "likelyExpired": bool(login.get("tokenLikelyExpired")),
        },
        "runtimeReady": runtime_ready,
        # [#46] 客服自检此前一个助手字段都没有，完整版本号与能力三态放在这里，
        # 不改日常界面措辞。_sanitize_support_payload 是无白名单的递归脱敏，
        # 新增字段不需要同步改脱敏规则。
        "browserHelper": browser_helper_status(),
        "helperCompatibility": current_helper_compatibility(login),
        "connectGuide": _support_connect_guide(),
        "environment": environment,
        "networkNotes": _support_network_notes(environment),
        "connectivity": connectivity,
        "interruptedTaskCount": interrupted_count,
        "supportUrlAvailable": bool(_safe_customer_support_url()),
        "privacy": "不含卡密、Token、Cookie、邮箱、完整本机路径、渠道信息和内部处理参数。",
    }
    result["rateLimit"] = cooldown
    result["supportText"] = build_support_copy_text(result)
    return result


def _support_connect_guide() -> dict[str, Any]:
    """客服自检用的“连接 Suno”三步结论；与界面同源，只保留白名单事实。"""
    try:
        status = {
            **token_status(),
            "browserHelper": browser_helper_status(),
            "googleLoginBrowser": google_login_browser_status(),
            "browserHelperInstallMode": browser_helper_install_mode(),
        }
        facts = connect_guide_payload(status)
        if not facts.get("connectGuide"):
            # 引导生成失败时不写“未连接”这种可能错误的结论，交给其余字段说明。
            return {}
        guide = dict(facts.get("connectGuide") or {})
        # 自检结果会进入复制内容和诊断报告：去掉脱敏账号标识，只留结论。
        guide["steps"] = [{**step, "text": "已连接"} if isinstance(step, dict) and step.get("id") == "account"
                          and str(step.get("text") or "").startswith("已连接") else step
                          for step in guide.get("steps") or []]
        guide["next"] = ""
        issue = {key: value for key, value in (facts.get("loginIssue") or {}).items()
                 if key in {"kind", "ageSeconds", "browserFamily"}}
        return {"guide": guide, "issue": issue,
                "facts": {"authKind": status.get("authKind") or "",
                          "loginRefreshAvailable": status.get("loginRefreshAvailable") is True,
                          "captureBlocked": facts.get("captureBlocked") is True,
                          "helperKnown": facts.get("helperKnown") is True}}
    except Exception as exc:
        log(f"support connect guide unavailable: {type(exc).__name__}")
        return {}


def _browser_helper_support_label(helper: Any) -> str:
    """[#46] 客服可读的助手状态：报到、能力、版本三件事分开说。

    版本有两个来源且可以不一致：/hello 心跳快照（``version``）与配对文件里记下的
    helperVersion（``bridgeRecordedVersion``）。两者都不是能力自报那条 body 带来的，
    所以这里逐个标注来源、不做静默回落 —— 一个无标注且可能来自三处的数字，正是
    本条要消除的歧义，客服据此无法判断差异出在哪一侧。
    """
    if not isinstance(helper, dict):
        return "未知"
    link = "已报到" if helper.get("detected") else "未报到"
    ability = {
        "confirmed": "能力已自报确认",
        "missing": "已配对但未自报可用能力",
        "unknown": "尚未收到能力自报（未确认，不代表旧功能不可用）",
    }.get(str(helper.get("capabilityState") or "unknown"), "未知")
    heartbeat = helper_compatibility.safe_version(helper.get("version"))
    recorded = helper_compatibility.safe_version(helper.get("bridgeRecordedVersion"))
    versions = "版本：心跳 {}／配对记录 {}".format(
        f"v{heartbeat}" if heartbeat else "未取得",
        f"v{recorded}" if recorded else "未取得")
    return f"{link}；{ability}；{versions}"


def _license_tls_support_lines(diag: Any) -> list[str]:
    """授权服务连不上时，给客服看的一行连接诊断；没有诊断就不加行。"""
    if not isinstance(diag, dict) or not diag:
        return []
    parts = [f"域名 {str(diag.get('host') or '未知')[:80]}"]
    handshake = str(diag.get("handshake") or "")
    issuer = diag.get("issuer") if isinstance(diag.get("issuer"), dict) else {}
    if handshake == "ok":
        name = " / ".join(x for x in (str(issuer.get("organization") or ""), str(issuer.get("commonName") or "")) if x)
        parts.append(f"证书签发者 {name or '读不出'}")
        if diag.get("interceptSuspected"):
            parts.append("疑似 HTTPS 被拦截（加速器、安全软件或代理）")
    elif handshake:
        parts.append(f"直连握手失败（{handshake[:40]}）")
    proxy = diag.get("systemProxy") if isinstance(diag.get("systemProxy"), dict) else {}
    parts.append("系统代理 " + ("、".join(f"{k}={v}" for k, v in list(proxy.items())[:3]) if proxy else "无"))
    skew = diag.get("clockSkewSeconds")
    if isinstance(skew, (int, float)):
        parts.append(f"本机比服务器{'快' if skew >= 0 else '慢'} {abs(int(skew))} 秒")
    return ["授权连接诊断：" + "；".join(parts)]


def build_support_copy_text(check: dict[str, Any]) -> str:
    environment = check.get("environment") if isinstance(check.get("environment"), dict) else {}
    proxy = environment.get("systemProxy") if isinstance(environment.get("systemProxy"), dict) else {}
    connectivity = check.get("connectivity") if isinstance(check.get("connectivity"), dict) else {}
    auth = connectivity.get("authorizationService") if isinstance(connectivity.get("authorizationService"), dict) else {}
    suno = connectivity.get("suno") if isinstance(connectivity.get("suno"), dict) else {}
    login = check.get("login") if isinstance(check.get("login"), dict) else {}
    issue = check.get("currentIssue") if isinstance(check.get("currentIssue"), dict) else {}
    if compat.IS_WINDOWS:
        arch_label = "ARM" if "arm" in str(check.get("arch") or "").lower() else "x64"
    else:
        arch_label = "Intel 芯片" if check.get("arch") == "x86_64" else "Apple 芯片"
    lines = [
        "风聆Studio 智能客服排障信息",
        f"诊断协议：{check.get('schema') or SUPPORT_DIAGNOSTIC_SCHEMA}",
        f"检查时间：{check.get('generatedAt') or ''}",
        f"版本：{check.get('appVersion') or ''}",
        f"芯片：{arch_label}",
        f"{'系统' if compat.IS_WINDOWS else 'macOS'}：{check.get('osVersion') or '未知'}",
        f"机器码：{check.get('machineId') or '未获取'}",
        "",
        f"当前结论：{check.get('conclusion') or '未发现明显异常'}",
        f"授权服务：{auth.get('message') or '未检查'}",
        *_license_tls_support_lines(auth.get("tlsDiagnostics")),
        f"Suno 连接：{suno.get('message') or '未检查'}",
        "Suno 登录：" + (
            "已安全连接" if login.get("connected") and login.get("verified") and not login.get("likelyExpired")
            else "需要重新连接" if login.get("connected")
            else "未连接"
        ),
        # [#46] 刻意与上一行分开两行：助手在线不等于 Suno 登录有效，
        # 把两件事写成一句正是本条要消除的歧义来源。
        "登录助手：" + _browser_helper_support_label(check.get("browserHelper")),
        "系统代理：HTTP={} HTTPS={} SOCKS={} 自动配置={}".format(
            "开" if proxy.get("httpEnabled") else "关",
            "开" if proxy.get("httpsEnabled") else "关",
            "开" if proxy.get("socksEnabled") else "关",
            "开" if proxy.get("automaticConfigEnabled") else "关",
        ),
        f"环境变量代理：{'有' if environment.get('environmentProxyConfigured') else '无'}",
        f"已连接 VPN：{int(environment.get('connectedVpnCount') or 0)} 个",
        f"运行组件：{'正常' if check.get('runtimeReady') else '不完整'}",
        f"异常中断历史：{int(check.get('interruptedTaskCount') or 0)} 条",
    ]
    # 从白名单事实重新生成，不把传入的自由文本或代理地址带进客服复制内容。
    lines.extend(["", "网络检查说明：", *_support_network_notes(environment)])
    # Rebuild fixed fields instead of copying free text into support logs.
    lines.extend(helper_compatibility.support_lines(check.get("helperCompatibility"))[2:])
    connect = check.get("connectGuide") if isinstance(check.get("connectGuide"), dict) else {}
    if connect.get("guide"):
        lines.extend(login_onboarding.support_lines(connect.get("guide"), connect.get("facts"),
                                                    connect.get("issue")))
    if issue:
        lines.extend([
            "",
            "最近问题：",
            f"错误代码：{issue.get('errorCode') or '无'}",
            f"发生阶段：{issue.get('stage') or '未能确定'}",
            f"问题说明：{issue.get('message') or '未能确定'}",
            f"是否可重试：{'是' if issue.get('retryable') else '否'}",
            f"请求编号：{issue.get('requestId') or '无'}",
            f"排障编号：{issue.get('supportId') or '无'}",
        ])
        if issue.get("source") == "download":
            lines.extend([f"发生时间：{issue.get('time') or '未知'}",
                          f"HTTP 状态：{issue.get('httpStatus') or '未知'}",
                          f"HTTP 类别：{issue.get('httpCategory') or 'unknown'}"])
        if issue.get("networkDetail"):
            lines.append(f"网络细分：{issue.get('networkDetail')}")
        actions = issue.get("actions") if isinstance(issue.get("actions"), list) else []
        if actions:
            lines.append("建议操作：")
            lines.extend(f"{index}. {item}" for index, item in enumerate(actions[:3], 1))
    download_issue = _safe_download_support_event(check.get("downloadIssue"))
    if download_issue and download_issue.get("supportId") != issue.get("supportId"):
        lines.extend(["", "最近下载事件：", f"发生时间：{download_issue['time']}",
                      "解决状态：" + ("后续下载已成功" if download_issue.get("resolved") else "未确认恢复"),
                      f"发生阶段：{download_issue['stage']}", f"错误代码：{download_issue['errorCode']}",
                      f"问题说明：{download_issue['message']}", f"排障编号：{download_issue['supportId']}",
                      f"HTTP 状态：{download_issue.get('httpStatus') or '未知'}",
                      f"HTTP 类别：{download_issue['httpCategory']}",
                      "建议操作：" + "；".join(download_issue["actions"])])
    batch = check.get("downloadBatch") or {}
    if batch.get("total"):
        lines.extend(["", "本批下载：共 {total} 首，成功 {succeeded} 首，失败 {failed} 首，取消 {cancelled} 首".format(**batch)])
        for row in batch.get("jobs", [])[:5]:
            event = _safe_download_support_event(row.get("supportEvent"))
            if event:
                lines.append(f"第 {row['index']} 首：{event['stage']}；{event['errorCode']}；{event['supportId']}；{event['message']}")
    lines.extend(_stem_support_lines(check.get("stemTask")))
    lines.extend(_update_recovery_support_lines(check.get("updateRecovery")))
    lines.extend(_cooldown_support_lines(check.get("rateLimit")))
    lines.extend([
        "",
        "请把这段文字完整发给风聆Studio 智能客服。",
        str(check.get("privacy") or ""),
    ])
    return _sanitize_support_text("\n".join(lines).strip() + "\n")


def _update_recovery_support_lines(state: Any) -> list[str]:
    if not isinstance(state, dict) or not state.get("pending"):
        return []
    lines = ["", "【更新恢复待处理】", "错误代码：UPDATE_RECOVERY_PENDING",
             "恢复标记：存在；自动更新已暂停，不要反复安装或删除副本。",
             "原版备份位置（已脱敏）：" + str(state.get("backupPath") or "无法读取，请联系客服"),
             "原版备份检测：" + ("存在" if state.get("backupPresent") else "未确认"),
             "本次失败新包检测：" + ("存在" if state.get("failedNewPresent") else "未确认")]
    lines.extend(["最近安装日志（仅脱敏状态）：", *(state.get("installLogTail") or ["无可读取的标准安装日志"])])
    return lines


def _cooldown_support_lines(state: Any) -> list[str]:
    if not isinstance(state, dict) or state.get("httpStatus") not in (409, 429):
        return []
    try:
        deadline = float(state["retryAt"])
        if state.get("active") and state.get("serverNow"):
            deadline = float(state["serverNow"]) + int(state.get("remainingSeconds") or 0)
        retry_at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(deadline))
    except (ValueError, TypeError, OverflowError, KeyError, OSError):
        retry_at = "未能确定"
    stages = {"upload": "上传请求", "processing": "云端处理", "service": "连接 Suno"}
    return [
        "", "【Suno 限流记录】",
        f"HTTP 状态：{state['httpStatus']}（已收到明确限流证据）",
        "发生阶段：" + stages.get(str(state.get("stage")), "连接 Suno"),
        "服务端提供等待头：" + ("是" if state.get("retryAfterPresent") else "否"),
        "等待依据：" + ("服务端等待时间（客户端可能采取更长冷却）" if state.get("waitSource") == "server" else "客户端退避；不是服务端恢复承诺"),
        f"剩余冷却：{int(state.get('remainingSeconds') or 0)} 秒",
        f"最早重试时间（本机时间）：{retry_at}",
        f"该账号已记录限流次数：{int(state.get('rateLimitCount') or 0)}",
        "后续结果：" + ("之后的上传已成功；本条仅保留排障记录" if state.get("resolved") else "尚无后续成功记录"),
        f"排障编号：{state.get('supportId') or '无'}",
        "冷却结束仅表示可以再试一次，不保证 Suno 已恢复；不要反复提交。",
    ]


def _stored_failure(item: dict[str, Any]) -> tuple[str, str]:
    """历史里的 failureCode 是任务结束时已经裁决的权威原因。

    旧记录没有稳定错误码时，才用已存 message 做兼容分类；
    不再拼接日志尾巴，避免把真实原因改写成偶然出现的“网络”。
    """
    code = str(item.get("failureCode") or "").strip().upper()
    if code in _FAILURE_MESSAGES:
        return code, _FAILURE_MESSAGES[code]
    message = str(item.get("message") or "").strip()
    # 1.0.1 等旧记录没有 failureCode，且 message 只有无意义的退出码；
    # 这时才允许用旧日志恢复原因。只要 message 本身有意义，就绝不让
    # 日志里的偶发“网络”等字样覆盖它。
    if not message or re.fullmatch(r"\[退出\]\s*退出码\s*=\s*-?\d+", message):
        return classify_failure(str(item.get("logs") or message))
    return classify_failure(message)


def _customer_history_message(item: dict[str, Any]) -> str:
    """把历代历史记录收敛为客户可理解、且不泄露内部处理路线的文案。"""
    status = str(item.get("status") or "").strip().lower()
    if status == "running":
        return "上传中，请勿关闭软件"
    if status == "stopped":
        return "已停止"
    if status == "success":
        library_status = str(item.get("libraryExportStatus") or "").strip().lower()
        local_download_failed = str(item.get("localDownloadStatus") or "").lower() == "failed"
        if library_status == "retry-needed":
            return "作品已生成 · 歌曲页面暂未同步，可点“打开链接”重新检查"
        if library_status == "pending":
            message = "作品已生成 · 正在准备歌曲页面"
            if local_download_failed:
                message += " · 本地副本未保存，不影响云端歌曲"
            return message
        if _safe_suno_song_url(item.get("songUrl")):
            message = "上传完成 · 已生成可 Cover 的歌曲页面"
            if local_download_failed:
                message += " · 本地副本未保存，不影响云端歌曲"
            return message
        return "上传完成"
    if status == "failed":
        return _stored_failure(item)[1]
    return "等待处理"


def _customer_history_title(value: Any) -> str:
    title = str(value or "").strip()
    normalized = title.replace("\\", "/")
    if normalized.startswith(("/", "~/")) or re.match(r"^[A-Za-z]:/", normalized):
        return normalized.rstrip("/").rsplit("/", 1)[-1]
    return title


def _legacy_windows_history_path() -> Path:
    return DATA_ROOT / "migration" / "windows-upload-history.json"


def _legacy_windows_history_items() -> list[dict[str, Any]]:
    if not compat.IS_WINDOWS:
        return []
    from windows_legacy_history import read_legacy_history
    try:
        return read_legacy_history(_legacy_windows_history_path())
    except (OSError, ValueError):
        return []


def customer_history_items() -> list[dict[str, Any]]:
    """历史页只拿展示所需白名单；日志、目录和内部摘要留在服务端。"""
    safe_items: list[dict[str, Any]] = []
    items = history_items()
    if compat.IS_WINDOWS:
        from windows_legacy_history import merge_legacy_history
        items = merge_legacy_history(items, _legacy_windows_history_items())
    for item in items:
        legacy_imported = item.get("legacyImported") is True
        safe_items.append({
            "id": str(item.get("id") or ""),
            "time": str(item.get("time") or ""),
            "title": _customer_history_title(item.get("title")),
            "status": str(item.get("status") or ""),
            "clipCount": 1 if (item.get("clipCount") or item.get("sourceCount")) else 0,
            "songUrl": _safe_suno_song_url(item.get("songUrl")),
            "accountLabel": str(item.get("accountLabel") or ""),
            "libraryExportStatus": str(item.get("libraryExportStatus") or ""),
            "localDownloadStatus": str(item.get("localDownloadStatus") or ""),
            # 旧版失败记录没有 workDir，真正是否可恢复必须由服务端
            # 在受控目录内严格验证。前端只用这个布尔值决定是否显示入口。
            "recoverableResult": (
                not legacy_imported
                and str(item.get("status") or "").strip().lower() in {"failed", "stopped"}
                and not _safe_suno_song_url(item.get("songUrl"))
            ),
            "message": _customer_history_message(item),
        })
        if legacy_imported:
            safe_items[-1]["legacyImported"] = True
            safe_items[-1]["message"] += " · 旧版记录"
    return safe_items


def write_history_items(items: list[dict[str, Any]]) -> None:
    with _history_lock:
        write_json(HISTORY_FILE, items[:200])


def add_history_item(payload: dict[str, Any]) -> str:
    item_id = f"{int(time.time() * 1000)}-{uuid.uuid4().hex[:8]}"
    item = {
        "id": item_id,
        "time": now_text(),
        "updatedAt": now_text(),
        **payload,
    }
    with _history_lock:
        items = history_items()
        items.insert(0, item)
        write_history_items(items)
    return item_id


def update_history_item(item_id: str, **updates: Any) -> None:
    if not item_id:
        return
    with _history_lock:
        items = history_items()
        for item in items:
            if item.get("id") == item_id:
                item.update(updates)
                item["updatedAt"] = now_text()
                write_history_items(items)
                return


def get_history_item(item_id: str) -> Optional[dict[str, Any]]:
    with _history_lock:
        for item in history_items():
            if item.get("id") == item_id:
                return item
    return None


_RECOVERY_EVIDENCE_NAMES = (
    "SUCCESS_SUMMARY.json",
    "render_state_final_clip.json",
    "render_state_restore_final_clip.json",
    "sliced_render_final_clip.json",
)
_RECOVERY_ID_RE = re.compile(r"[0-9A-Za-z_-]{8,128}")


def _safe_history_run_dir(value: Any) -> Optional[Path]:
    """只允许在当前分发系列的 RUN_DIR 中恢复。

    历史文件可能来自旧版或被手工修改，因此不能把它里的任意
    ``workDir`` 当成可读路径；同时拒绝符号链接跳出受控目录。
    """
    raw = str(value or "").strip()
    if not raw:
        return None
    candidate = Path(raw).expanduser()
    try:
        if candidate.is_symlink():
            return None
        resolved = candidate.resolve(strict=True)
        root = RUN_DIR.resolve(strict=True)
        if not resolved.is_dir() or resolved == root:
            return None
        if os.path.commonpath((str(root), str(resolved))) != str(root):
            return None
        return resolved
    except (OSError, RuntimeError, ValueError):
        return None


def _run_state_history_id(run_dir: Path) -> str:
    state = read_json(run_dir / "RUN_STATE.json", {}) or {}
    if not isinstance(state, dict):
        return ""
    value = str(state.get("historyId") or "").strip()
    return value if re.fullmatch(r"[0-9A-Za-z-]{8,96}", value) else ""


def _run_has_recovery_evidence(run_dir: Path) -> bool:
    return any((run_dir / name).is_file() for name in _RECOVERY_EVIDENCE_NAMES)


def _history_started_epoch(item: dict[str, Any]) -> Optional[float]:
    value = str(item.get("time") or "").strip()
    try:
        return time.mktime(time.strptime(value, "%Y-%m-%d %H:%M:%S"))
    except (OverflowError, ValueError):
        return None


def _run_dir_started_epoch(run_dir: Path) -> Optional[float]:
    try:
        return time.mktime(time.strptime(run_dir.name, "%Y%m%d_%H%M%S"))
    except (OverflowError, ValueError):
        return None


def _normalized_local_path(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        return os.path.normcase(str(Path(raw).expanduser().resolve(strict=False)))
    except (OSError, RuntimeError, ValueError):
        return ""


def _run_source_path(run_dir: Path) -> str:
    """从明确白名单证据中读取旧任务的原始音频路径。"""
    for name in (
        "SUCCESS_SUMMARY.json",
        "fast_restore_manifest.json",
        "carrier_shards_manifest.json",
        "split_manifest.json",
    ):
        payload = read_json(run_dir / name, {}) or {}
        if not isinstance(payload, dict):
            continue
        source = payload.get("sourcePath") or payload.get("source")
        normalized = _normalized_local_path(source)
        if normalized:
            return normalized
    return ""


def _legacy_run_matches_history(run_dir: Path, item: dict[str, Any]) -> bool:
    """旧版没有 historyId；必须同时满足时间和音源身份，不能只靠时间认领。"""
    run_started = _run_dir_started_epoch(run_dir)
    history_started = _history_started_epoch(item)
    history_source = _normalized_local_path(item.get("sourcePath"))
    run_source = _run_source_path(run_dir)
    if (
        run_started is None
        or history_started is None
        or not history_source
        or not run_source
        or abs(run_started - history_started) > 180
        or not hmac.compare_digest(run_source, history_source)
    ):
        return False

    # 同一音频短时间内重复上传时，旧版没有足够信息区分两次任务；
    # 这种情况宁可拒绝恢复，也不能把后一次结果挂到前一次历史。
    for other in history_items():
        if str(other.get("id") or "") == str(item.get("id") or ""):
            continue
        other_started = _history_started_epoch(other)
        other_source = _normalized_local_path(other.get("sourcePath"))
        if (
            other_started is not None
            and other_source
            and abs(run_started - other_started) <= 180
            and hmac.compare_digest(other_source, history_source)
        ):
            return False
    return True


def _find_history_run_dir(item: dict[str, Any]) -> Path:
    """优先使用 historyId 精确关联；旧版还必须匹配时间与音源身份。"""
    history_id = str(item.get("id") or "").strip()
    if not re.fullmatch(r"[0-9A-Za-z-]{8,96}", history_id):
        raise RuntimeError("这条历史记录缺少有效编号，无法安全恢复。")

    stored = _safe_history_run_dir(item.get("workDir"))
    if stored is not None:
        linked_id = _run_state_history_id(stored)
        if linked_id and not hmac.compare_digest(linked_id, history_id):
            raise RuntimeError("本地运行记录与该历史不匹配，已停止恢复。")
        legacy_stored_matches = bool(not linked_id and _legacy_run_matches_history(stored, item))
        if _run_has_recovery_evidence(stored) and (
            hmac.compare_digest(linked_id, history_id) or legacy_stored_matches
        ):
            return stored

    exact: list[Path] = []
    try:
        state_paths = list(RUN_DIR.rglob("RUN_STATE.json"))
    except OSError:
        state_paths = []
    for state_path in state_paths:
        run_dir = _safe_history_run_dir(state_path.parent)
        if run_dir is None or not _run_has_recovery_evidence(run_dir):
            continue
        if hmac.compare_digest(_run_state_history_id(run_dir), history_id):
            exact.append(run_dir)
    exact = list(dict.fromkeys(exact))
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        raise RuntimeError("找到多个同编号运行记录，为避免打开错误歌曲，已停止恢复。")

    # 1.9.5 及更早的运行目录没有 RUN_STATE。只有时间、音源路径均
    # 一致且候选唯一时才恢复；不用歌名做关联，避免同名歌误匹配。
    history_started = _history_started_epoch(item)
    legacy: list[Path] = []
    if history_started is not None:
        try:
            children = list(RUN_DIR.iterdir())
        except OSError:
            children = []
        for child in children:
            run_dir = _safe_history_run_dir(child)
            if run_dir is None or _run_state_history_id(run_dir):
                continue
            if _run_has_recovery_evidence(run_dir) and _legacy_run_matches_history(run_dir, item):
                legacy.append(run_dir)
    legacy = list(dict.fromkeys(legacy))
    if len(legacy) == 1:
        return legacy[0]
    if len(legacy) > 1:
        raise RuntimeError("同一时间段找到多个候选作品，为避免打开错误歌曲，已停止恢复。")
    raise RuntimeError("本机没有找到这次上传的完成证据，请导出诊断报告。")


def _read_recoverable_cloud_result(run_dir: Path) -> dict[str, Any]:
    for name in _RECOVERY_EVIDENCE_NAMES:
        path = run_dir / name
        if not path.is_file() or path.is_symlink():
            continue
        payload = read_json(path, {}) or {}
        if not isinstance(payload, dict):
            continue
        status = str(payload.get("status") or "").strip().lower()
        render_id = str(payload.get("renderId") or payload.get("id") or "").strip()
        audio_url = str(payload.get("audioUrl") or payload.get("audio_url") or "").strip()
        try:
            parsed_audio = urllib.parse.urlparse(audio_url)
        except Exception:
            parsed_audio = None
        audio_host = str(getattr(parsed_audio, "hostname", "") or "").lower()
        if (
            status != "complete"
            or not _RECOVERY_ID_RE.fullmatch(render_id)
            or parsed_audio is None
            or parsed_audio.scheme != "https"
            or not (audio_host == "suno.ai" or audio_host.endswith(".suno.ai"))
        ):
            continue
        # 证据中的候选地址可能来自旧版或被本机文件篡改；歌曲页始终
        # 只由已验证的云端 renderId 重建，绝不接受另一个歌曲 ID。
        song_url = f"https://suno.com/song/{render_id}"
        return {
            "renderId": render_id,
            "audioUrl": audio_url,
            "songUrlCandidate": song_url,
            "localDownloadStatus": str(payload.get("localDownloadStatus") or ""),
            "evidenceFile": name,
        }
    raise RuntimeError("找到了本地任务目录，但没有可验证的云端完成证据。")


def _replace_recovered_history_item(item_id: str, **updates: Any) -> None:
    with _history_lock:
        items = history_items()
        for item in items:
            if str(item.get("id") or "") != item_id:
                continue
            item.update(updates)
            item.pop("failureCode", None)
            item["updatedAt"] = now_text()
            write_history_items(items)
            return
    raise RuntimeError("没有找到这条历史记录。")


def recover_history_result(history_id: str, *, auto_open: bool = True) -> dict[str, Any]:
    item = get_history_item(history_id)
    if not item:
        raise RuntimeError("没有找到这条历史记录。")
    if str(item.get("status") or "").strip().lower() == "running":
        raise RuntimeError("这次上传仍在进行，不需要恢复。")

    recorded_account = str(item.get("accountLabel") or "").strip()
    current_account = str(token_status().get("accountLabel") or "").strip()
    if (
        recorded_account
        and current_account
        and not hmac.compare_digest(recorded_account, current_account)
    ):
        raise RuntimeError("请先连接这次上传时使用的 Suno 账号，再尝试恢复歌曲。")

    existing_url = _safe_suno_song_url(item.get("songUrl"))
    if existing_url:
        opened = bool(auto_open and open_result_url(existing_url))
        return {
            "recovered": False,
            "confirmed": True,
            "opened": opened,
            "message": "这条记录已有歌曲页面。" if opened else "歌曲链接已保留，请先在 Chrome 或 Edge 中登录 Suno 后再打开。",
        }

    run_dir = _find_history_run_dir(item)
    result = _read_recoverable_cloud_result(run_dir)
    candidate = str(result["songUrlCandidate"])
    confirmed = _song_page_available_url(candidate)
    message = (
        "已恢复云端歌曲记录。"
        if confirmed
        else "已恢复云端完成证据，歌曲页面正在同步，无需重新上传。"
    )
    _replace_recovered_history_item(
        history_id,
        status="success",
        message=message,
        workDir=str(run_dir),
        renderId=result["renderId"],
        audioUrl=result["audioUrl"],
        localDownloadStatus=result.get("localDownloadStatus") or "unknown",
        songUrl=candidate if confirmed else "",
        songUrlCandidate=candidate,
        libraryExportStatus="confirmed" if confirmed else "pending",
        resultPageConfirmed=confirmed,
        sunoStatus="complete",
        recoveredResult=True,
        recoveredAt=now_text(),
    )

    opened = False
    if confirmed:
        opened = bool(auto_open and open_result_url(candidate))
        if auto_open and not opened:
            message += " 请先在已配对的 Chrome 或 Edge 中打开 Suno，再点“打开链接”。"
    else:
        start_song_page_followup(history_id, candidate, auto_open=auto_open)
    return {
        "recovered": True,
        "confirmed": confirmed,
        "opened": opened,
        "message": message,
    }


def _song_page_available_url(url: Any, timeout_seconds: float = 4.0) -> bool:
    safe_url = _safe_suno_song_url(url)
    if not safe_url:
        return False
    song_id = safe_url.rsplit("/", 1)[-1]
    # 只以当前账号的作品列表为权威确认。匿名 HTML 会受公开范围、页面骨架和
    # 站点改版影响，不能证明客户账号里真的出现了可操作歌曲页。
    try:
        status = token_status()
    except Exception:
        status = {}
    if status.get("tokenLikelyExpired") and _token_refresh_callback is not None:
        try:
            _token_refresh_callback(timeout_sec=15)
        except Exception as exc:
            log(f"song page follow-up token refresh failed: {type(exc).__name__}")
    token_data = read_json(TOKEN_FILE, {}) or {}
    token = str(token_data.get("token") or "")
    if not token:
        return False
    try:
        import dev_backend as _dev_backend
        client = _dev_backend.SunoClient(token, str(token_data.get("deviceId") or ""))
        feed = client.api(
            "POST",
            "/api/feed/v3",
            {"filters": {"ids": {"presence": "True", "clipIds": [song_id]}}, "limit": 1},
            timeout=max(5, int(timeout_seconds) + 2),
        )
        for clip in (feed.get("clips") or []) if isinstance(feed, dict) else []:
            if not isinstance(clip, dict) or str(clip.get("id") or "") != song_id:
                continue
            if (
                str(clip.get("status") or "").lower() == "complete"
                and str(clip.get("audio_url") or "").strip()
            ):
                return True
    except Exception:
        pass
    return False


def _finish_song_page_followup(history_id: str, song_url: str, *, auto_open: bool) -> None:
    item = get_history_item(history_id) or {}
    if str(item.get("status") or "") != "success":
        return
    account_label = str(item.get("accountLabel") or "").strip()
    message = "上传完成 · 已生成可 Cover 的歌曲页面"
    if account_label:
        message += f" · 上传账号 {account_label}"
    update_history_item(
        history_id,
        message=message,
        songUrl=song_url,
        songUrlCandidate=song_url,
        libraryExportStatus="confirmed",
        resultPageConfirmed=True,
    )
    with job_lock:
        job = current_job
        if job and job.history_id == history_id:
            job.update_summary({
                "songUrl": song_url,
                "songUrlCandidate": song_url,
                "libraryExportStatus": "confirmed",
                "resultPageConfirmed": True,
            })
            job.append("[完成] 可 Cover 的歌曲页面已生成，正在自动打开。\n")
    with job_lock:
        active_job = current_job
        another_upload_running = bool(
            active_job
            and active_job.history_id != history_id
            and active_job.running
        )
    if auto_open and not another_upload_running and open_result_url(song_url):
        with job_lock:
            job = current_job
            if job and job.history_id == history_id:
                job.update_summary({
                    "resultAutoOpened": True,
                    "resultAutoOpenedKind": "song",
                })


def _mark_song_page_followup_timeout(history_id: str) -> None:
    item = get_history_item(history_id) or {}
    if str(item.get("status") or "") != "success" or str(item.get("songUrl") or "").strip():
        return
    message = "作品已生成 · 歌曲页面暂未同步，可稍后点“打开链接”重新检查"
    update_history_item(
        history_id,
        message=message,
        libraryExportStatus="retry-needed",
        resultPageConfirmed=False,
    )
    with job_lock:
        job = current_job
        if job and job.history_id == history_id:
            job.update_summary({
                "libraryExportStatus": "retry-needed",
                "resultPageConfirmed": False,
            })
            job.append("[完成] 作品已生成；歌曲页面暂未同步，可稍后重新检查。\n")


def _song_page_followup_worker(
    history_id: str,
    song_url: str,
    *,
    auto_open: bool = True,
    interval_seconds: float = _SONG_PAGE_FOLLOWUP_INTERVAL_SECONDS,
    max_checks: int = _SONG_PAGE_FOLLOWUP_MAX_CHECKS,
) -> None:
    try:
        total_checks = max(1, int(max_checks))
        for index in range(total_checks):
            item = get_history_item(history_id) or {}
            if str(item.get("status") or "") != "success":
                return
            if str(item.get("songUrl") or "").strip():
                return
            if _song_page_available_url(song_url):
                _finish_song_page_followup(history_id, song_url, auto_open=auto_open)
                return
            if interval_seconds > 0 and index + 1 < total_checks:
                time.sleep(float(interval_seconds))
        log(f"song page follow-up timed out: history={history_id}")
        _mark_song_page_followup_timeout(history_id)
    finally:
        with _song_page_followup_lock:
            _song_page_followups.discard(history_id)


def start_song_page_followup(
    history_id: str,
    song_url: str,
    *,
    auto_open: bool = True,
    interval_seconds: float = _SONG_PAGE_FOLLOWUP_INTERVAL_SECONDS,
    max_checks: int = _SONG_PAGE_FOLLOWUP_MAX_CHECKS,
) -> bool:
    safe_url = _safe_suno_song_url(song_url)
    if not history_id or not safe_url:
        return False
    with _song_page_followup_lock:
        if history_id in _song_page_followups:
            return False
        _song_page_followups.add(history_id)
    existing = get_history_item(history_id) or {}
    message = "作品已生成 · 正在准备可 Cover 的歌曲页面，无需重新上传"
    account_label = str(existing.get("accountLabel") or "").strip()
    if account_label:
        message += f" · 上传账号 {account_label}，请用同一账号登录浏览器查看"
    update_history_item(
        history_id,
        libraryExportStatus="pending",
        resultPageConfirmed=False,
        message=message,
    )
    threading.Thread(
        target=_song_page_followup_worker,
        args=(history_id, safe_url),
        kwargs={
            "auto_open": auto_open,
            "interval_seconds": interval_seconds,
            "max_checks": max_checks,
        },
        daemon=True,
        name=f"fengling-song-page-{history_id[-8:]}",
    ).start()
    return True


def resume_song_page_followups() -> int:
    """重启软件后只恢复最近一条歌曲页追踪。

    历史里可能积累多条旧版 ``pending`` 记录；若全部同时恢复，会让每条记录
    都周期性查询 Suno，并造成历史文件并发写入。当前上传在结束时已经会立即
    启动追踪，重启场景只需接回最新的一条即可。
    """
    latest_pending = next((
        item for item in history_items()[:20]
        if str(item.get("status") or "") == "success"
        and str(item.get("libraryExportStatus") or "").lower() == "pending"
    ), None)
    if not latest_pending:
        return 0
    candidate = _safe_suno_song_url(latest_pending.get("songUrlCandidate"))
    if not candidate:
        return 0
    timestamp = str(
        latest_pending.get("finishedAt")
        or latest_pending.get("updatedAt")
        or latest_pending.get("time")
        or ""
    )
    try:
        age_seconds = time.time() - time.mktime(time.strptime(timestamp, "%Y-%m-%d %H:%M:%S"))
    except Exception:
        return 0
    if age_seconds < 0 or age_seconds > _SONG_PAGE_RESUME_MAX_AGE_SECONDS:
        return 0
    if start_song_page_followup(
        str(latest_pending.get("id") or ""), candidate, auto_open=True
    ):
        return 1
    return 0


def reconcile_interrupted_history() -> int:
    """启动新后台时，把上次异常退出遗留的 running 记录收成可清理终态。

    调用点位于端口确认无人占用、当前新 Server 已创建之后；因此磁盘上任何
    running 都不可能属于本进程，不能永久向客户谎报“仍在上传”。
    """
    changed = 0
    with _history_lock:
        items = history_items()
        for item in items:
            if str(item.get("status") or "").strip().lower() != "running":
                continue
            item.update({
                "status": "stopped",
                "message": "上传未完成（软件被关闭）",
                "finishedAt": now_text(),
                "updatedAt": now_text(),
            })
            changed += 1
        if changed:
            write_history_items(items)
    return changed


def clear_failed_history() -> dict[str, int]:
    with _history_lock:
        items = history_items()
        # 按钮语义是“清除失败/中断”：只删明确终态，
        # running/历史未知状态全部保留，避免丢失正在上传的本单。
        removable = {"failed", "stopped"}
        kept = [
            item for item in items
            if str(item.get("status") or "").strip().lower() not in removable
        ]
        write_history_items(kept)
        return {"removed": len(items) - len(kept), "kept": len(kept)}


# ── [2026-07-19 体验修复] ⑨：本地临时文件清理 ─────────────────────────────
# 只统计/删除「上传工作目录（derived/auto_recut_run 下各次运行目录）」和
# 「上传暂存源文件（uploads/）」两类内容；绝不碰 token、卡密、历史记录、
# 支持与诊断数据。已完成的歌曲保存在 Suno 线上，不受本地清理影响。
_LOCAL_TEMP_KEEP_NAMES = {"ratelimit_episodes.jsonl"}  # 限流标定日志，极小且持续有用


def _human_bytes(size: float) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{value:.1f} GB"


def _dir_file_size(path: Path) -> int:
    total = 0
    try:
        for root, _dirs, files in os.walk(path):
            for name in files:
                try:
                    total += (Path(root) / name).stat().st_size
                except OSError:
                    continue
    except OSError:
        pass
    return total


_LOCAL_TEMP_INFO_CACHE: dict[str, Any] = {"at": 0.0, "key": None, "value": None}


def _invalidate_local_temp_info_cache() -> None:
    _LOCAL_TEMP_INFO_CACHE.update(at=0.0, key=None, value=None)


def local_temp_info() -> dict[str, Any]:
    """统计可清理的本地临时文件总量（不上传、不删除，只读）。"""
    now = time.monotonic()
    cache_key = (str(RUN_DIR), str(UPLOAD_DIR))
    cached = _LOCAL_TEMP_INFO_CACHE.get("value")
    if (_LOCAL_TEMP_INFO_CACHE.get("key") == cache_key and isinstance(cached, dict)
            and now - float(_LOCAL_TEMP_INFO_CACHE.get("at") or 0.0) < 5.0):
        return dict(cached)
    total = 0
    run_count = 0
    upload_count = 0
    try:
        children = list(RUN_DIR.iterdir()) if RUN_DIR.exists() else []
    except OSError:
        children = []
    for child in children:
        if child.name in _LOCAL_TEMP_KEEP_NAMES:
            continue
        if child.is_dir():
            run_count += 1
            total += _dir_file_size(child)
        elif child.is_file():
            try:
                total += child.stat().st_size
            except OSError:
                continue
    try:
        up_children = list(UPLOAD_DIR.iterdir()) if UPLOAD_DIR.exists() else []
    except OSError:
        up_children = []
    for child in up_children:
        upload_count += 1
        if child.is_dir():
            total += _dir_file_size(child)
        else:
            try:
                total += child.stat().st_size
            except OSError:
                continue
    result = {
        "bytes": total,
        "human": _human_bytes(total),
        "runCount": run_count,
        "uploadCount": upload_count,
    }
    _LOCAL_TEMP_INFO_CACHE.update(at=now, key=cache_key, value=dict(result))
    return result


def ensure_cleanup_allowed() -> None:
    """[2026-07-20 清理升级] 上传任务运行中禁止清理线上记录：
    清理会把当前任务正在使用/刚传完的素材移入回收站，直接破坏进行中的歌曲。"""
    with job_lock:
        busy = bool(current_job and current_job.running) or _job_starting
        cleaning = _cleanup_running
    if busy:
        raise RuntimeError("上传进行中，等当前歌曲完成后再清理线上记录。")
    if cleaning:
        raise RuntimeError("正在清理临时文件，请完成后再清理线上记录。")


def upload_job_running() -> bool:
    with job_lock:
        return bool(current_job and current_job.running) or _job_starting


_cooldown_stores: dict[str, upload_cooldown.CooldownStore] = {}
_cooldown_store_lock = threading.Lock()


def _upload_cooldown_store() -> upload_cooldown.CooldownStore:
    path = DATA_ROOT / "evidence/network/upload_cooldown.json"
    with _cooldown_store_lock:
        key = str(path)
        if key not in _cooldown_stores:
            _cooldown_stores[key] = upload_cooldown.CooldownStore(path)
        return _cooldown_stores[key]


def _upload_account_key() -> str:
    data = read_json(TOKEN_FILE, {}) or {}
    if not isinstance(data, dict) or not data.get("token") or int(data.get("authSchema") or 0) < 3:
        return ""
    subject = str(data.get("accountSubject") or _jwt_subject(str(data.get("token") or "")))
    return upload_cooldown.account_key(subject)


def upload_cooldown_status(*, include_resolved: bool = False) -> dict[str, Any]:
    account = _upload_account_key()
    state = _upload_cooldown_store().snapshot(account)
    if state:
        # Called while reserve_upload_start holds job_lock, so do not acquire it
        # recursively. Recheck the captured job/account before exposing a promise.
        job = current_job
        scheduled = bool(state.get("active") and job and not _app_closing
                         and job.cooldown_account_key == account and job.auto_retry_scheduled())
        if scheduled:
            login = token_status()
            scheduled = bool(login.get("token") and login.get("accountVerified")
                             and not login.get("tokenLikelyExpired") and current_job is job
                             and not _app_closing and _upload_account_key() == account
                             and job.auto_retry_scheduled())
        state["autoRetryScheduled"] = scheduled
    return {} if state.get("resolved") and not state.get("active") and not include_resolved else state


def _record_upload_cooldown(job: Job, incoming: dict[str, Any]) -> None:
    state = _upload_cooldown_store().record(job.cooldown_account_key, incoming)
    if state:
        job.set_auto_retry(incoming.get("autoRetryScheduled") is True)
        # 不把事件混进上传成功摘要，也不把账号摘要输出给客户。
        job.set_summary_value("rateLimit", state)
        error = customer_error_payload("SERVICE_BUSY", support_id=state["supportId"])
        if job.cooldown_account_key == _upload_account_key():
            record_support_event(error)


class UploadCooldownError(RuntimeError):
    def __init__(self, state: dict[str, Any]):
        self.state = state
        super().__init__("Suno 正在限制请求，请等倒计时结束后再试一次，不要连续点击上传。")

    def payload(self) -> dict[str, Any]:
        error = customer_error_payload("SERVICE_BUSY", support_id=self.state["supportId"])
        error.update({"message": str(self), "retryable": False,
                      "actions": ["等待页面冷却倒计时结束", "结束后只重试一次；仍受限时继续等待", "仍有疑问请复制本次问题给智能客服"]})
        return {"ok": False, "errorCode": "SERVICE_BUSY", "message": str(self),
                "supportId": self.state["supportId"], "customerError": error, "rateLimit": self.state}


def ensure_upload_not_cooling() -> None:
    state = upload_cooldown_status()
    if state.get("active"):
        raise UploadCooldownError(state)


def reserve_upload_start() -> None:
    """在授权/预检前预留上传；与退出及本地清理原子协调。"""
    global _job_starting
    # 与 reserve_app_shutdown 一致：始终先活动锁、后上传锁，避免反向死锁。
    # 关闭检查与占位必须在同一临界区，不能只在 shutdown-confirm 时补查。
    with _DOWNLOAD_ACTIVITY_LOCK:
        if _app_closing:
            raise UploadPreflightError(
                "APP_CLOSING", "软件正在退出，请重新打开后再上传。", "reopen-app")
        if _library_delete_running:
            raise RuntimeError("正在核对歌曲删除结果，请稍后再上传。")
        with job_lock:
            if _cleanup_running:
                raise RuntimeError("正在清理临时文件，请稍后再开始上传。")
            if (current_job and current_job.running) or _job_starting:
                raise RuntimeError("已有任务正在运行。")
            ensure_upload_not_cooling()
            _job_starting = True


def release_upload_start() -> None:
    global _job_starting
    with _DOWNLOAD_ACTIVITY_LOCK, job_lock:
        _job_starting = False


def launch_reserved_upload(*args, **kwargs):
    """Publish the child atomically with install shutdown's closing reservation.

    Preflight may have started before the customer clicks install. It must not
    spawn an orphan upload after shutdown has already cancelled current_job.
    """
    global current_job, _job_starting
    with _UPLOAD_LAUNCH_LOCK:
        with _DOWNLOAD_ACTIVITY_LOCK:
            if _app_closing:
                history_id = kwargs.get("history_id")
                if history_id:
                    update_history_item(history_id, status="stopped", finishedAt=now_text(),
                                        message="软件正在退出或安装新版，本次上传已停止。")
                raise UploadPreflightError("APP_CLOSING", "软件正在退出或安装新版，请重新打开后再上传。", "reopen-app")
        job = start_job(*args, **kwargs)
        with _DOWNLOAD_ACTIVITY_LOCK, job_lock:
            current_job = job
            _job_starting = False
        return job


def reserve_cleanup(initial_state: Optional[dict[str, Any]] = None) -> None:
    """原子预留清理权；只有完全空闲时才能进入扫描/删除阶段。"""
    global _cleanup_running, _cleanup_state
    with _DOWNLOAD_ACTIVITY_LOCK, job_lock:
        if _app_closing:
            raise RuntimeError("软件正在退出，请重新打开后再清理。")
        if _library_delete_running:
            raise RuntimeError("正在核对歌曲删除结果，请稍后再清理。")
        if (current_job and current_job.running) or _job_starting:
            raise RuntimeError("上传进行中，等当前歌曲完成后再清理。")
        if _cleanup_running:
            raise RuntimeError("正在执行清理，请勿重复操作。")
        _cleanup_running = True
        if initial_state is not None:
            with _cleanup_state_lock:
                _cleanup_state = dict(initial_state)


def release_cleanup() -> None:
    global _cleanup_running
    with job_lock:
        _cleanup_running = False


def cancel_online_cleanup() -> None:
    with _cleanup_state_lock:
        control = _cleanup_state.get("control")
        if _cleanup_state.get("running"):
            _cleanup_state["stopping"] = True
            if control:
                data = cleanup_protocol.read(control)
                cleanup_protocol.write(control, {**data, "cancelled": True})


def cleanup_support_summary() -> dict[str, Any]:
    data = cleanup_protocol.read(CLEANUP_REQUEST_FILE.with_name("cleanup_latest_support.json"))
    safe = {}
    for key in ("total", "deleted", "remaining"):
        value = data.get(key)
        if type(value) is int and value >= 0:
            safe[key] = value
    reason = data.get("stopReason")
    if reason in cleanup_protocol.MESSAGES:
        safe["stopReason"] = reason
    if data.get("mode") in {"scan", "delete"}:
        safe["mode"] = data["mode"]
    if re.fullmatch(r"CL-[A-F0-9]{12}", str(data.get("supportId") or "")):
        safe["supportId"] = data["supportId"]
    return safe


def invalidate_cleanup_scan() -> None:
    cancel_online_cleanup()
    cleanup_protocol.write(CLEANUP_REQUEST_FILE, {})
    with _cleanup_state_lock:
        _cleanup_state["result"] = {}
        _cleanup_state["message"] = cleanup_protocol.MESSAGES["account_changed"]


def online_cleanup_status() -> dict[str, Any]:
    with _cleanup_state_lock:
        state = dict(_cleanup_state)
    # Never expose another account's old list, even while an operation is ending.
    if state.get("accountKey") and state["accountKey"] != _upload_account_key():
        cancel_online_cleanup()
        cleanup_protocol.write(CLEANUP_REQUEST_FILE, {})
        with _cleanup_state_lock:
            _cleanup_state["result"] = {}
        return {"ok": True, "running": bool(state.get("running")), "stopping": True,
                "message": cleanup_protocol.MESSAGES["account_changed"], "result": {}}
    progress = cleanup_protocol.read(state["progress"]) if state.get("progress") else {}
    return {"ok": True, "running": bool(state.get("running")), "stopping": bool(state.get("stopping")),
            "mode": state.get("mode", ""), "progress": progress,
            "result": state.get("result", {}), "message": state.get("message", ""),
            "supportId": state.get("supportId", "")}


def run_online_cleanup(mode: str, scan_id: str = "", *, reset: bool = False) -> dict[str, Any]:
    global _cleanup_state
    support_id = "CL-" + uuid.uuid4().hex[:12].upper()
    job_dir = CLEANUP_REQUEST_FILE.parent / "cleanup-jobs" / uuid.uuid4().hex
    reserve_cleanup({"running": True, "mode": mode, "accountKey": _upload_account_key(),
                     "supportId": support_id, "stopping": False})
    try:
        if mode == "scan":
            # Invalidate before login/network preflight: failure cannot reuse an old list.
            cleanup_protocol.write(CLEANUP_REQUEST_FILE, {})
        ensure_upload_login()
        account = _upload_account_key()
        if not account:
            raise RuntimeError("无法确认当前 Suno 账号，请重新连接后再扫描。")
        cooldown_path = CLEANUP_REQUEST_FILE.parent / "cleanup-cooldowns" / (account + ".json")
        cooldown = cleanup_protocol.read(cooldown_path) or cleanup_protocol.read(CLEANUP_REQUEST_FILE.with_name("cleanup_cooldown.json"))
        if cooldown.get("accountKey") == account and float(cooldown.get("until") or 0) > time.time():
            wait = max(1, int(float(cooldown["until"]) - time.time()))
            raise RuntimeError(f"限流保护等待尚未结束，请至少等待 {wait} 秒再试；不保证届时恢复。")
        request = cleanup_protocol.read(CLEANUP_REQUEST_FILE)
        if mode == "delete":
            cleanup_protocol.validate_scan(request, account, INSTANCE_ID, scan_id)
            if not request.get("clips"):
                raise RuntimeError("没有可清理的记录，请先扫描。")
        job_dir.mkdir(parents=True, mode=0o700)
        control, progress = job_dir / "control.json", job_dir / "progress.json"
        args = ["--scan-uploaded-clips"]
        if mode == "delete":
            snapshot = job_dir / "request.json"
            cleanup_protocol.write(snapshot, request)
            cleanup_protocol.write(CLEANUP_REQUEST_FILE, {})
            args = ["--delete-uploaded-clips", str(snapshot)]
        with _cleanup_state_lock:
            stopping = bool(_cleanup_state.get("stopping"))
            cleanup_protocol.write(control, {"jobId": job_dir.name, "accountKey": account, "cancelled": stopping, "resetScan": reset is True})
            _cleanup_state.update({"control": control, "progress": progress, "accountKey": account})
        data = run_backend_json(args + ["--cleanup-control", str(control), "--cleanup-progress", str(progress)], timeout=3600)
        if account != _upload_account_key():
            raise RuntimeError(cleanup_protocol.MESSAGES["account_changed"])
        data["supportId"] = support_id
        data["appVersion"] = APP_VERSION
        data["editionMarker"] = ui_identity.marker()
        if float(data.get("retryAfterSeconds") or 0) > 0:
            cleanup_protocol.write(cooldown_path, {"accountKey": account,
                "until": time.time() + float(data["retryAfterSeconds"])})
        # Fresh ID for partial results prevents a stale tab from deleting newer results.
        stamp = {"accountKey": account, "instanceId": INSTANCE_ID, "scanId": uuid.uuid4().hex, "scannedAt": time.time()}
        saved = data if mode == "scan" else {"clips": data.get("remainingClips", []), "total": data.get("failed", 0)}
        cleanup_protocol.write(CLEANUP_REQUEST_FILE, {**saved, **stamp})
        data["scanId"] = stamp["scanId"]
        with _cleanup_state_lock:
            _cleanup_state["result"] = data
        cleanup_protocol.write(CLEANUP_REQUEST_FILE.with_name("cleanup_latest_support.json"), {
            "supportId": support_id, "appVersion": APP_VERSION, "editionMarker": ui_identity.marker(),
            "mode": mode, "finishedAt": time.time(), "stopReason": data.get("stopReason") or
            (data.get("scanStats") or {}).get("scanAbortReason", ""),
            "total": int(data.get("total") or 0), "deleted": int(data.get("deleted") or 0),
            "remaining": int(data.get("failed") or 0), "scanComplete": (data.get("scanStats") or {}).get("scanComplete"),
        })
        return {"ok": True, **data}
    except Exception as exc:
        # Raw subprocess output can contain URLs or file names; never return it to customers.
        if not job_dir.exists():
            message = str(exc)
        else:
            message = "本次清理没有完整完成。已停止后续操作，请重新扫描核对结果；不要连续点击清理。"
        with _cleanup_state_lock:
            _cleanup_state = {**_cleanup_state, "result": {}, "message": message, "supportId": support_id}
        return {"ok": False, "message": message, "supportId": support_id}
    finally:
        with _cleanup_state_lock:
            _cleanup_state["running"] = False
        release_cleanup()


def clean_local_temp() -> dict[str, Any]:
    """删除本地临时文件。有任务在跑时拒绝，避免删到正在使用的工作目录。"""
    reserve_cleanup()
    try:
        info = local_temp_info()
        # 旧版运行目录是 Workspace 临时记录的最后反查凭据。必须先将
        # 白名单进度文件回填到长期索引，回填失败就不能删 RUN_DIR。
        try:
            import dev_backend as _dev_backend
            _dev_backend.backfill_uploaded_clip_evidence(RUN_DIR.parent.parent)
        except Exception as exc:
            raise RuntimeError("临时记录的识别凭据保存失败，本次未执行清理，请重试。") from exc
        removed = 0
        try:
            children = list(RUN_DIR.iterdir()) if RUN_DIR.exists() else []
        except OSError:
            children = []
        for child in children:
            if child.name in _LOCAL_TEMP_KEEP_NAMES:
                continue
            try:
                if child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink(missing_ok=True)
                removed += 1
            except OSError:
                continue
        try:
            up_children = list(UPLOAD_DIR.iterdir()) if UPLOAD_DIR.exists() else []
        except OSError:
            up_children = []
        for child in up_children:
            try:
                if child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink(missing_ok=True)
                removed += 1
            except OSError:
                continue
        return {**info, "removedEntries": removed}
    finally:
        _invalidate_local_temp_info_cache()
        release_cleanup()


def compact_log_tail(lines: list[str], max_chars: int = 4000) -> str:
    text = "".join(lines).strip()
    return text[-max_chars:] if len(text) > max_chars else text


def last_meaningful_log_line(lines: list[str]) -> str:
    for raw in reversed(lines):
        line = raw.strip()
        if (
            not line
            or line.startswith("{")
            or line in ("}", "[", "]")
            or line.startswith("[退出]")
        ):
            continue
        return line
    return ""


def classify_failure(text: str) -> tuple[str, str]:
    """把内部错误归一化成人话；历史页和诊断报告共用，避免只显示退出码。"""
    low = str(text or "").lower()
    # 日志里可能先出现一次已自动恢复的 401，必须优先保留后续真正的业务失败原因。
    if any(marker in low for marker in ("copyrighted lyrics", "audible_magic", "upload_failure_lyrics_copyright", "suno 拒绝")):
        return "PLATFORM_REJECTED", _FAILURE_MESSAGES["PLATFORM_REJECTED"]
    if any(marker in low for marker in (
        "云端最终处理未完成",
        "最终状态=",
        "最终歌曲缺少音频地址",
        "缺少已确认的最终歌曲页面",
    )):
        return "INCOMPLETE_RESULT", _FAILURE_MESSAGES["INCOMPLETE_RESULT"]
    if any(marker in low for marker in (
        "full song 任务已从 suno 队列中消失",
        "full song 导出未完成",
        "full song 已渲染，但未在 suno 作品库中找到",
    )):
        return "FINAL_EXPORT_FAILED", _FAILURE_MESSAGES["FINAL_EXPORT_FAILED"]
    if "429" in low or "rate limit" in low or "too many requests" in low or "限流" in low:
        return "SERVICE_BUSY", _FAILURE_MESSAGES["SERVICE_BUSY"]
    if "409" in low or "conflict" in low or "任务冲突" in low:
        return "SERVICE_CONFLICT", _FAILURE_MESSAGES["SERVICE_CONFLICT"]
    if "403" in low or "forbidden" in low:
        return "SERVICE_FORBIDDEN", _FAILURE_MESSAGES["SERVICE_FORBIDDEN"]
    if any(marker in low for marker in (
        "已有任务正在运行", "正在清理临时文件", "已有上传任务", "already running",
    )):
        return "UPLOAD_ALREADY_RUNNING", _FAILURE_MESSAGES["UPLOAD_ALREADY_RUNNING"]
    if re.search(
        r"no such file or directory[^\n]*(?:ffprobe|ffmpeg)", low
    ) or any(marker in low for marker in (
        "no such file or directory: 'ffprobe'",
        'no such file or directory: "ffprobe"',
        "no such file or directory: 'ffmpeg'",
        'no such file or directory: "ffmpeg"',
        "软件安装包缺少音频处理组件 ffmpeg",
        "没有找到 ffmpeg",
        "缺少音频处理组件",
    )):
        return "RUNTIME_MISSING", _FAILURE_MESSAGES["RUNTIME_MISSING"]
    # [2026-07-19 分类修复] 文件损坏/格式不受支持必须优先于网络判定：
    # 日志里常驻的防空闲休眠提示带"网络连接"字样，曾把损坏 mp3 的解码失败
    # （fast_restore 主流程"无法读取音频时长/预解码失败" + carrier 兜底"音频解码失败"）
    # 错误吞成 NETWORK，误导客户去检查网络。真实网络错误不含下列信号，不受影响。
    if any(marker in low for marker in (
        "moov atom not found", "invalid data found", "无法读取音频",
        "音频解码失败", "解码失败", "decode 失败", "decode失败", "ffprobe", "ffmpeg",
    )):
        return "BAD_FILE", _FAILURE_MESSAGES["BAD_FILE"]
    if any(marker in low for marker in ("401", "unauthorized", "登录已过期", "登录无效", "登录状态无效")):
        return "AUTH_EXPIRED", _FAILURE_MESSAGES["AUTH_EXPIRED"]
    if any(marker in low for marker in (
        "timed out", "timeout", "connection", "urlopen error", "ssl:",
        "网络", "无法连接", "连接失败", "remote end closed", "temporary failure",
    )):
        return "NETWORK", _FAILURE_MESSAGES["NETWORK"]
    if any(marker in low for marker in ("no space left", "enospc", "磁盘空间不足")):
        return "DISK_FULL", _FAILURE_MESSAGES["DISK_FULL"]
    if any(marker in low for marker in ("license error", "license failed", "卡密", "授权校验失败")):
        return "LICENSE", _FAILURE_MESSAGES["LICENSE"]
    return "UNKNOWN", _FAILURE_MESSAGES["UNKNOWN"]


def _sanitize_support_text(value: Any) -> str:
    """诊断包脱敏：不输出 token、卡密、Cookie、邮箱、用户名路径和带签名参数的 URL。"""
    text = str(value or "")
    home = str(Path.home())
    if home:
        text = text.replace(home, "~")
    try:
        token = str((read_json(TOKEN_FILE, {}) or {}).get("token") or "")
        if token:
            text = text.replace(token, "<REDACTED_TOKEN>")
    except Exception:
        pass
    try:
        if license_client is not None:
            license_key = str(license_client.current_license_key() or "")
            if license_key:
                text = text.replace(license_key, "<REDACTED_LICENSE>")
    except Exception:
        pass
    text = re.sub(r"(?i)(authorization\s*[:=]\s*bearer\s+)[^\s\"']+", r"\1<REDACTED>", text)
    text = re.sub(r"(?i)(cookie\s*[:=]\s*)[^\r\n]+", r"\1<REDACTED>", text)
    text = re.sub(r"\beyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b", "<REDACTED_JWT>", text)
    text = re.sub(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b", "<REDACTED_ID>", text)
    text = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "<REDACTED_EMAIL>", text)
    text = re.sub(r"(https?://[^\s?\"']+)\?[^\s\"']+", r"\1?<REDACTED_QUERY>", text)
    return text


def _sanitize_support_payload(value: Any) -> Any:
    """在诊断 ZIP 最终写入边界递归脱敏所有字符串。"""
    if isinstance(value, dict):
        return {str(key): _sanitize_support_payload(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_support_payload(item) for item in value]
    if isinstance(value, str):
        return _sanitize_support_text(value)
    return value


def diagnostic_lines(text: str, limit: int = 30, force_summary: bool = True) -> list[str]:
    """只留下稳定错误码和安全状态；旧原始日志中的内部处理方法一律不进入诊断包。"""
    raw_text = str(text or "")
    code, message = classify_failure(raw_text)
    has_failure_evidence = bool(re.search(
        r"\[错误\]|\[退出\]\s*退出码\s*=\s*(?!0\b)|401|403|429|unauthor|网络|超时|timeout|"
        r"connection|ssl|ffmpeg|ffprobe|解码|no space|enospc|失败|拒绝|copyright|卡密|授权校验失败",
        raw_text,
        re.I,
    ))
    stem_events = []
    for raw in raw_text.splitlines():
        match = _STEM_REQUEST_EVENT_RE.fullmatch(raw.strip())
        if match:
            event = _safe_stem_request_event(*match.groups()[:3], int(match.group(4)))
            if event and event not in stem_events:
                stem_events.append(event)
    if not force_summary and not has_failure_evidence:
        if stem_events:
            return stem_events[-max(1, int(limit)):]
        return []
    out = [f"[{code}] {message}", *stem_events]
    seen = set(out)
    for raw in raw_text.splitlines():
        line = raw.strip()
        if not line:
            continue
        exit_match = re.match(r"\[退出\]\s*退出码\s*=\s*(-?\d+)", line)
        if exit_match:
            line = f"[PROCESS_EXIT] code={exit_match.group(1)}"
        elif code == "AUTH_EXPIRED" and re.search(r"401|unauthor|登录.*(过期|无效|失败)", line, re.I):
            line = "[AUTH] Suno 登录状态无效"
        elif code == "NETWORK" and re.search(r"网络|超时|timeout|connection|ssl|urlopen", line, re.I):
            line = "[NETWORK] 网络连接中断或超时"
        elif code == "RUNTIME_MISSING" and re.search(r"ffmpeg|ffprobe|运行组件|安装包缺少", line, re.I):
            line = "[RUNTIME] 软件运行组件缺失"
        elif code == "BAD_FILE" and re.search(r"ffmpeg|ffprobe|解码|invalid data|moov|无法读取音频", line, re.I):
            # [2026-07-19 分类修复] 诊断行同步 BAD_FILE 分类
            line = "[AUDIO] 音频文件损坏或无法解码"
        elif code == "DISK_FULL" and re.search(r"no space|enospc|磁盘空间", line, re.I):
            line = "[DISK] 磁盘空间不足"
        else:
            continue
        if line not in seen:
            seen.add(line)
            out.append(line)
    return out[-max(1, int(limit)):]


def _tail_text(path: Path, max_bytes: int = 200_000) -> str:
    try:
        with path.open("rb") as f:
            size = f.seek(0, os.SEEK_END)
            f.seek(max(0, size - max_bytes))
            return f.read().decode("utf-8", "replace")
    except Exception:
        return ""


def _diagnostic_log_tail(max_bytes: int = 200_000) -> str:
    """Read one bounded tail across the rotated and current application logs."""
    limit = max(1, int(max_bytes))
    rotated = LOG_FILE.with_suffix(LOG_FILE.suffix + ".1")
    with _log_lock:
        combined = "\n".join(
            text for text in (
                _tail_text(rotated, limit),
                _tail_text(LOG_FILE, limit),
            )
            if text
        )
    if not combined:
        return ""
    raw = combined.encode("utf-8", "replace")
    return raw[-limit:].decode("utf-8", "replace")


def safe_mtime_text(path: Path) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(path.stat().st_mtime))
    except Exception:
        return ""


def build_customer_support_summary(summary: dict[str, Any], history: list[dict[str, Any]]) -> str:
    """生成可直接复制给客服/智能客服的中文摘要，内容与 JSON 一致但更易阅读。"""
    self_check = summary.get("selfCheck") if isinstance(summary.get("selfCheck"), dict) else {}
    env = summary.get("environment") if isinstance(summary.get("environment"), dict) else {}
    proxy = env.get("systemProxy") if isinstance(env.get("systemProxy"), dict) else {}
    cleanup = summary.get("lastCleanupScan") if isinstance(summary.get("lastCleanupScan"), dict) else {}
    license_error = summary.get("lastLicenseError") if isinstance(summary.get("lastLicenseError"), dict) else {}
    try:
        disk_free = int(env.get("diskFreeBytes"))
    except (TypeError, ValueError):
        disk_free = -1
    disk_label = f"{round(disk_free / (1024 ** 3), 2)} GB" if disk_free >= 0 else "未知"
    lines: list[str] = []
    if self_check:
        lines.extend([
            str(self_check.get("supportText") or build_support_copy_text(self_check)).strip(),
            "",
            "以下为完整报告附加明细：",
            "",
        ])
    lines.extend([
        "风聆Studio 客服排障摘要",
        f"生成时间：{summary.get('generatedAt') or ''}",
        f"版本：{summary.get('appVersion') or ''}",
        f"系统：{summary.get('platform') or ''}",
        "",
        "【网络与本机环境】",
        "系统代理：HTTP={}，HTTPS={}，SOCKS={}，自动配置={}".format(
            "开" if proxy.get("httpEnabled") else "关",
            "开" if proxy.get("httpsEnabled") else "关",
            "开" if proxy.get("socksEnabled") else "关",
            "开" if proxy.get("automaticConfigEnabled") else "关",
        ),
        f"环境变量代理：{'有' if env.get('environmentProxyConfigured') else '无'}",
        f"已连接 VPN 数量：{int(env.get('connectedVpnCount') or 0)}",
        f"磁盘剩余：{disk_label}",
    ])
    if license_error.get("errorCode"):
        lines.extend([
            "",
            "【最近一次卡密/授权错误】",
            f"错误代码：{license_error.get('errorCode')}",
            f"网络原因：{license_error.get('networkDetail') or '未识别'}",
            f"连接线路：{_LICENSE_ROUTE_LABELS.get(str(license_error.get('route') or ''), '未记录')}",
            f"请求编号：{license_error.get('requestId') or '无'}",
            f"发生时间：{license_error.get('time') or '未知'}",
        ])
    failures = [item for item in history if str(item.get("status") or "").lower() == "failed"][:5]
    lines.extend(["", "【最近上传失败】"])
    if not failures:
        lines.append("最近记录中没有失败任务。")
    for index, item in enumerate(failures, 1):
        details = item.get("reasonDetails") if isinstance(item.get("reasonDetails"), dict) else {}
        lines.extend([
            f"{index}. {item.get('time') or '时间未知'}｜{item.get('title') or '未命名音频'}",
            f"   错误代码：{item.get('failureCode') or 'UNKNOWN'}",
            f"   失败阶段：{details.get('stage') or '未能确定'}",
            f"   结论：{item.get('message') or '上传失败'}",
        ])
        observations = details.get("observations") if isinstance(details.get("observations"), list) else []
        actions = details.get("recommendedActions") if isinstance(details.get("recommendedActions"), list) else []
        if observations:
            lines.append("   已观察到：" + "；".join(str(value) for value in observations))
        if actions:
            lines.append("   建议：" + "；".join(str(value) for value in actions))
    lines.extend([
        "",
        "【最近一次线上记录扫描】",
        f"扫描时间：{cleanup.get('lastScanAt') or '尚未扫描'}",
        f"作品库检查：{int(cleanup.get('recordsInspected') or 0)} 条",
        f"历史记录核验：{int(cleanup.get('workspaceLookups') or 0)} 条",
        f"可清理：{int(cleanup.get('deletableCount') or 0)} 条，待确认：{int(cleanup.get('reviewCount') or 0)} 条，受保护：{int(cleanup.get('protectedCount') or 0)} 条",
        "扫描是否完整：" + ({True: "是", False: "否"}.get(cleanup.get("scanComplete"), "未知（未扫描或旧记录未提供完整性）")),
    ])
    if cleanup.get("scanStopReason"):
        lines.append("作品库扫描说明：" + str(cleanup["scanStopReason"]))
    if cleanup.get("scanAbortMessage"):
        lines.append("扫描中止说明：" + str(cleanup["scanAbortMessage"]))
    if int(cleanup.get("workspaceLookupSkipped") or 0):
        lines.append(f"尚未查询的历史记录：{int(cleanup['workspaceLookupSkipped'])} 条")
    if int(cleanup.get("workspaceLookupFailures") or 0):
        lines.append(f"未完成核验：{int(cleanup.get('workspaceLookupFailures') or 0)} 条（网络或服务响应异常）")
    operation = summary.get("lastCleanupOperation") or {}
    if operation:
        lines.extend(["", "【最近一次清理操作】", f"请求编号：{operation.get('supportId') or '未记录'}",
                      f"已核验清理：{operation.get('deleted', 0)}；未确认：{operation.get('remaining', 0)}",
                      "停止原因：" + cleanup_protocol.MESSAGES.get(operation.get("stopReason"), "未记录")])
    lines.extend(_cooldown_support_lines(summary.get("rateLimit")))
    lines.extend(["", "请把完整诊断 ZIP 发给客服；不要只截取其中一张图。", ""])
    return _sanitize_support_text("\n".join(lines))


def export_diagnostic_report(*, self_check: Optional[dict[str, Any]] = None) -> Path:
    """生成可微信发送的脱敏 ZIP；不含音频、token、卡密和内部处理参数。"""
    SUPPORT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    report = SUPPORT_DIR / f"风聆Studio诊断报告-{stamp}.zip"
    status = token_status()
    history = history_items()[:20]
    safe_history: list[dict[str, Any]] = []
    for item in history:
        combined = "\n".join((str(item.get("message") or ""), str(item.get("logs") or "")))
        item_status = str(item.get("status") or "").strip().lower()
        if item_status == "success":
            code, message, diagnostics = "", "上传完成", []
        elif item_status == "running":
            code, message, diagnostics = "", "上传中", []
        elif item_status == "stopped":
            code, message, diagnostics = "", "已停止", []
        else:
            code, message = _stored_failure(item)
            diagnostics = (
                [f"[{code}] {message}"]
                if item.get("failureCode")
                else diagnostic_lines(combined)
            )
        safe_history.append({
            "time": item.get("time") or "",
            "title": _customer_history_title(item.get("title")),
            "status": item.get("status") or "",
            "exitCode": item.get("exitCode"),
            "failureCode": code,
            "message": message,
            "diagnostics": diagnostics,
            "reasonDetails": failure_details(code, combined) if code else {},
        })
    license_file = getattr(license_client, "LICENSE_FILE", DATA_ROOT / "license.json") if license_client is not None else DATA_ROOT / "license.json"
    with job_lock:
        active_job = current_job
    current_task: dict[str, Any] = {"running": False}
    if active_job is not None:
        task_text = active_job.text()
        task_code, task_message = classify_failure(task_text)
        if active_job.running:
            if "作品库" in task_text or "[渲染]" in task_text:
                safe_stage = "正在确认作品库结果"
            elif "上传" in task_text:
                safe_stage = "正在上传"
            else:
                safe_stage = "正在准备"
        else:
            safe_stage = "已结束"
        current_task = {
            "running": bool(active_job.running),
            "title": Path(str(active_job.title or "")).name,
            "stage": safe_stage,
            "elapsedSeconds": round(max(0.0, time.time() - float(active_job.started_at)), 1),
            "exitCode": active_job.finished_code,
            "finalStatus": active_job.final_status or "",
            "failureCode": task_code if not active_job.running and active_job.final_status != "success" else "",
            "message": task_message if not active_job.running and active_job.final_status != "success" else "",
            "reasonDetails": (
                failure_details(task_code, task_text)
                if not active_job.running and active_job.final_status != "success"
                else {}
            ),
        }
    last_license_error = read_json(LAST_LICENSE_ERROR_FILE, {}) or {}
    safe_license_error = {
        "errorCode": str(last_license_error.get("errorCode") or ""),
        "networkDetail": customer_network_detail(last_license_error.get("detailCode")),
        "requestId": str(last_license_error.get("requestId") or "")[:64],
        "time": str(last_license_error.get("time") or ""),
        "route": _safe_license_route(last_license_error.get("route")),
    }
    last_transport = {}
    try:
        info = license_client.last_transport_info() if license_client is not None else {}
        if isinstance(info, dict) and info:
            last_transport = {
                "route": _safe_license_route(info.get("route")),
                "ok": bool(info.get("ok")),
                "networkDetail": customer_network_detail(info.get("detailCode")),
                "detailCode": str(info.get("detailCode") or "")[:32] if str(info.get("detailCode") or "") in _NETWORK_DETAIL_MESSAGES else "",
                "attempts": int(info.get("attempts") or 0),
                "elapsedMs": int(info.get("elapsedMs") or 0),
                "certificates": str(info.get("certificates") or "")[:32],
                # 每条线路各自的失败原因（只留白名单里的线路名和原因码）。
                "routeDetails": [
                    {"route": _safe_license_route(item.get("route")),
                     "networkDetail": customer_network_detail(item.get("detailCode"))}
                    for item in (info.get("routeDetails") or [])[:4]
                    if isinstance(item, dict) and _safe_license_route(item.get("route"))
                ],
            }
    except Exception:
        last_transport = {}
    cleanup_scan = read_json(CLEANUP_REQUEST_FILE, {}) or {}
    cleanup_stats = cleanup_scan.get("scanStats") if isinstance(cleanup_scan, dict) else {}
    cleanup_stats = cleanup_stats if isinstance(cleanup_stats, dict) else {}
    cleanup_complete = cleanup_stats.get("scanComplete")
    abort_messages = {
        "rate_limited": "Suno 暂时限制请求，已停止后续查询；恢复时间尚未确认，请勿反复重试",
        "login_expired": "Suno 登录已失效，已停止后续查询；请重新连接同一个账号",
        "access_denied": "Suno 拒绝扫描请求（403），已停止后续查询；具体原因尚未确认",
    }
    feed_stop_messages = {
        "complete": "已扫描到作品库末页",
        "page_limit": "记录较多，本次只检查了部分作品库记录",
        "invalid_response": "作品库响应不完整，无法确认剩余记录",
        "request_failed": "读取作品库中途失败，无法确认剩余记录",
        **abort_messages,
    }
    safe_cleanup = {
        "lastScanAt": safe_mtime_text(CLEANUP_REQUEST_FILE),
        "deletableCount": int(cleanup_scan.get("total") or 0) if isinstance(cleanup_scan, dict) else 0,
        "reviewCount": int(cleanup_scan.get("reviewTotal") or 0) if isinstance(cleanup_scan, dict) else 0,
        "protectedCount": int(cleanup_scan.get("protectedCount") or 0) if isinstance(cleanup_scan, dict) else 0,
        "pagesScanned": int((cleanup_stats or {}).get("pagesScanned") or 0),
        "recordsInspected": int((cleanup_stats or {}).get("recordsInspected")
                                if (cleanup_stats or {}).get("recordsInspected") is not None
                                else int((cleanup_stats or {}).get("clipsInspected") or 0)
                                + int((cleanup_stats or {}).get("lookupAttempted") or 0)),
        "workspaceLookups": int((cleanup_stats or {}).get("lookupAttempted") or 0),
        "workspaceLookupFailures": int((cleanup_stats or {}).get("lookupFailed") or 0),
        "workspaceLookupSkipped": int(cleanup_stats.get("lookupSkipped") or 0),
        "scanComplete": cleanup_complete if isinstance(cleanup_complete, bool) else None,
        "scanStopReason": feed_stop_messages.get(str(cleanup_stats.get("feedStopReason") or ""), ""),
        "scanAbortMessage": abort_messages.get(str(cleanup_stats.get("scanAbortReason") or ""), ""),
        "feedRequestFailures": int(cleanup_stats.get("feedRequestFailures") or 0),
        "feedInvalidResponses": int(cleanup_stats.get("feedInvalidResponses") or 0),
    }
    check = dict(self_check or run_support_self_check(live_checks=False))
    summary = {
        "diagnosticSchema": SUPPORT_DIAGNOSTIC_SCHEMA,
        "generatedAt": now_text(),
        "app": APP_NAME,
        "appVersion": APP_VERSION,
        "platform": platform.platform(),
        "pythonVersion": platform.python_version(),
        "login": {
            "connected": bool(status.get("token")),
            "source": status.get("tokenSource") or "",
            "likelyExpired": bool(status.get("tokenLikelyExpired")),
            "ageMinutes": status.get("tokenAgeMinutes") or 0,
        },
        "licenseCachePresent": Path(license_file).exists(),
        "historyCount": len(history_items()),
        "currentTask": current_task,
        "rateLimit": upload_cooldown_status(include_resolved=True),
        "lastLicenseError": safe_license_error,
        "lastLicenseTransport": last_transport,
        "lastDownloadEvent": latest_download_support_event(),
        "downloadBatch": download_batch_support_summary(),
        "environment": safe_environment_summary(),
        "lastCleanupScan": safe_cleanup,
        "lastCleanupOperation": cleanup_support_summary(),
        "updateRecovery": update_recovery_status(include_log=True),
        "selfCheck": check,
        "privacy": "不含音频、Token、Cookie、卡密、邮箱、完整本机路径和内部处理参数。",
    }
    app_events = diagnostic_lines(_diagnostic_log_tail(), limit=30, force_summary=False)
    download_event = latest_download_support_event()
    if download_event:
        app_events.append("[下载] {time} {stage} {errorCode} {supportId} {message}".format(**download_event))
    for row in summary["downloadBatch"].get("jobs", []):
        if row.get("supportEvent"):
            app_events.append("[批量下载第 {} 首] ".format(row["index"]) +
                              "{time} {stage} {errorCode} {supportId} {message}".format(**row["supportEvent"]))
    # Refresh ownership after all slow reads, including log/environment probes.
    # Never carry a former account's self-check into a newly exported ZIP.
    stem_task = current_stem_diagnostic()
    summary["stemTask"] = stem_task
    check["stemTask"] = stem_task
    if (check.get("currentIssue") or {}).get("source") == "stems":
        check["currentIssue"] = _stem_support_issue(stem_task)
        check["conclusion"] = check["currentIssue"].get("message") or "分轨任务当前没有可报告的错误"
    check["supportText"] = build_support_copy_text(check)
    app_events.extend(_stem_support_lines(stem_task))
    if not app_events:
        app_events = ["[OK] 最近应用日志未发现错误事件"]
    readme = (
        "风聆Studio 脱敏诊断报告\n"
        "请把整个 ZIP 发送给客服，不要解压后遗漏文件。\n"
        "报告不包含原始歌曲、Suno Token、Cookie、卡密或邮箱。\n"
    )
    # JSON 白名单只限制字段，客户文件名/标题本身仍可能含邮箱或完整路径。
    # 在唯一写出边界再递归脱敏一次，避免任何新增字段绕过隐私承诺。
    safe_summary_payload = _sanitize_support_payload(summary)
    safe_history_payload = _sanitize_support_payload(safe_history)
    customer_summary = _sanitize_support_text(
        build_customer_support_summary(safe_summary_payload, safe_history_payload)
    )
    safe_app_events = [_sanitize_support_text(item) for item in app_events]
    with zipfile.ZipFile(report, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("说明.txt", readme)
        zf.writestr("客服排障摘要.txt", customer_summary)
        zf.writestr("系统摘要.json", json.dumps(safe_summary_payload, ensure_ascii=False, indent=2))
        zf.writestr("最近上传记录.json", json.dumps(safe_history_payload, ensure_ascii=False, indent=2))
        zf.writestr("应用事件.txt", "\n".join(safe_app_events) + "\n")
    try:
        os.chmod(report, 0o600)
    except Exception:
        pass
    return report


def bool_from_payload(value: Any, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on", "y"}


def float_from_payload(value: Any, default: float, low: float, high: float) -> float:
    try:
        number = float(value)
    except Exception:
        number = default
    return max(low, min(high, number))


def normalize_upload_mode(value: Any) -> str:
    """客户上传模式只保留两种稳定值。

    旧版页面会传 split；升级后必须仍默认走快速上传，不能因为旧页面或
    未知值意外切到耗时更长的完美上传。
    """
    mode = str(value or "").strip().lower()
    return "perfect" if mode == "perfect" else "fast"


def latest_success_summary(started_at: float) -> dict[str, Any]:
    best_path: Optional[Path] = None
    best_mtime = 0.0
    for path in RUN_DIR.rglob("SUCCESS_SUMMARY.json"):
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if mtime + 2 < started_at or mtime <= best_mtime:
            continue
        best_path = path
        best_mtime = mtime
    if not best_path:
        return {}
    data = read_json(best_path, {}) or {}
    return data if isinstance(data, dict) else {}


def _strict_success_ok(summary: dict[str, Any], render: bool = True) -> tuple[bool, str]:
    """[2026-07-19 体验修复] ⑦：成功判定收紧——后端进程退出码为 0 还不够，
    必须同时满足：Suno 最终状态 complete + 有最终歌曲/音频地址 + （有云端
    校验结果时）时长校验通过。render=False 的任务不产出最终音频，跳过收紧。"""
    if not render:
        return True, ""
    # 1.2：仅保存 Studio 工程仍不算成功；Full Song complete + audio_url 后已经
    # 生成真实作品。歌曲页索引较慢时标为 pending，不得误报失败诱导客户重传。
    status = str(summary.get("status") or "").strip().lower()
    if status != "complete":
        return False, f"最终状态={summary.get('status') or '未知'}"
    if not str(summary.get("audioUrl") or "").strip():
        return False, "最终歌曲缺少音频地址"
    library_status = str(summary.get("libraryExportStatus") or "confirmed").strip().lower()
    if library_status == "pending":
        return True, ""
    song_url = str(summary.get("songUrl") or "").strip()
    if not re.match(r"^https://suno\.com/song/[^/?#]+", song_url):
        return False, "缺少已确认的最终歌曲页面"
    return True, ""


def finish_job_history(job: Job) -> None:
    if not job.history_id:
        return
    summary = job.summary_snapshot()
    if job.finished_code == 0 and not summary.get("workDir"):
        summary.update(latest_success_summary(job.started_at - 5))
        job.update_summary(summary)
    if job.finished_code == 0:
        # [2026-07-19 体验修复] ⑦：先过严格成功判定，不过则按失败写历史，
        # 前端凭 job.final_status 决定是否显示 100%
        strict_ok, strict_reason = _strict_success_ok(summary, render=bool(getattr(job, "render", True)))
        if not strict_ok:
            job.set_final_status("failed")
            support_id = _new_support_id()
            customer_error = customer_error_payload(
                "INCOMPLETE_RESULT",
                "云端最终处理未完成，请重新上传。",
                support_id=support_id,
            )
            job.set_summary_value("customerError", customer_error)
            record_support_event(customer_error)
            update_history_item(
                job.history_id,
                status="failed",
                message=customer_error["message"],
                failureCode="INCOMPLETE_RESULT",
                supportId=support_id,
                reasonDetails={
                    "stage": customer_error["stage"],
                    "retryable": customer_error["retryable"],
                    "recommendedActions": customer_error["actions"],
                },
                finishedAt=now_text(),
                exitCode=job.finished_code,
                logs="\n".join(diagnostic_lines(job.text(), limit=40)),
            )
            return
        job.set_final_status("success")
        song_url = str(summary.get("songUrl") or "").strip()
        song_url_candidate = str(summary.get("songUrlCandidate") or "").strip()
        project_url = str(summary.get("projectUrl") or "").strip()
        # [2026-07-19 默认整曲] 回退兜底成功的，在历史文案里说明通道已切换（不暴露分段手法）
        # [2026-07-19 切分兜底] 整曲双拦后走 10 秒切分保底成功的，历史里明确标注通道
        # 客户侧只展示结果，不泄露内部处理路线、参数和兜底机制。
        library_pending = str(summary.get("libraryExportStatus") or "").lower() == "pending"
        success_message = (
            "作品已生成 · 正在准备可 Cover 的歌曲页面，无需重新上传"
            if library_pending else "上传完成"
        )
        # [2026-07-19 体验修复] ④⑤⑧：成功记录标注本次上传账号，提示用同一账号
        # 在默认浏览器里查看，避免"传在A账号、看的是B账号"
        account_label = str(getattr(job, "account_label", "") or "").strip()
        if account_label:
            success_message += f" · 上传账号 {account_label}，请用同一账号登录浏览器查看"
        update_history_item(
            job.history_id,
            status="success",
            message=success_message,
            accountLabel=account_label,
            slicedFallback=bool(summary.get("slicedFallback")),
            forceSliceUpload=bool(summary.get("forceSliceUpload")),
            segmentCount=summary.get("segmentCount"),
            finishedAt=now_text(),
            exitCode=job.finished_code,
            workDir=summary.get("workDir"),
            projectId=summary.get("projectId"),
            projectSaved=bool(summary.get("projectSaved")),
            projectUrl=project_url,
            versionId=summary.get("versionId"),
            clipCount=summary.get("clipCount"),
            totalSeconds=summary.get("totalSeconds"),
            renderId=summary.get("renderId"),
            audioUrl=summary.get("audioUrl"),
            localAudioPath=summary.get("localAudioPath"),
            localDownloadStatus=summary.get("localDownloadStatus"),
            localDownloadErrorCode=summary.get("localDownloadErrorCode"),
            localDownloadWarning=summary.get("localDownloadWarning"),
            songUrl=summary.get("songUrl"),
            songUrlCandidate=song_url_candidate,
            libraryExportStatus=summary.get("libraryExportStatus"),
            resultPageConfirmed=bool(summary.get("resultPageConfirmed")),
            sunoStatus=summary.get("status"),
            logs=compact_log_tail(job.line_items()),
        )
        # 所有上传工作流都在同一个成功回调里打开最终试听页，避免某个
        # 新工作流只写 SUCCESS_SUMMARY、却漏掉打开浏览器的动作。
        # Library 索引延迟时，裸 audio_url 虽然能播放，却没有“三个点 → Cover”。
        # 此时先把上传判成功，再后台追踪真正 /song/ 页面；页面就绪后自动打开。
        if library_pending and _safe_suno_song_url(song_url_candidate):
            job.set_summary_value("resultAutoOpened", False)
            job.append("[完成] 最终音频已生成，正在后台准备可 Cover 的歌曲页面。\n")
            start_song_page_followup(job.history_id, song_url_candidate, auto_open=True)
            return
        result_url = song_url or str(summary.get("audioUrl") or "").strip() or project_url
        if result_url:
            job.set_summary_value("resultAutoOpened", False)
            try:
                if open_result_url(result_url):
                    job.update_summary({
                        "resultAutoOpened": True,
                        "resultAutoOpenedKind": (
                            "song" if song_url else "audio" if summary.get("audioUrl") else "project"
                        ),
                    })
                else:
                    job.append("[完成] 系统未能打开 Suno 试听页，请点“打开结果”重试。\n")
            except Exception as exc:
                job.append(f"[完成] 自动打开 Suno 试听页失败：{exc}\n")
        else:
            job.set_summary_value("resultAutoOpened", False)
        return
    status = "stopped" if job.finished_code is not None and job.finished_code < 0 else "failed"
    job.set_final_status(status)
    _failure_code, message = classify_failure(job.text())
    support_id = ""
    reason_details: dict[str, Any] = {}
    if status == "failed":
        support_id = _new_support_id()
        customer_error = customer_error_payload(
            _failure_code,
            message,
            support_id=support_id,
        )
        job.set_summary_value("customerError", customer_error)
        record_support_event(customer_error)
        message = customer_error["message"]
        reason_details = {
            "stage": customer_error["stage"],
            "retryable": customer_error["retryable"],
            "recommendedActions": customer_error["actions"],
        }
    update_history_item(
        job.history_id,
        status=status,
        message=message,
        failureCode=_failure_code,
        supportId=support_id,
        reasonDetails=reason_details,
        finishedAt=now_text(),
        exitCode=job.finished_code,
        logs="\n".join(diagnostic_lines(job.text(), limit=40)),
    )


def _result_page_pending(payload: dict[str, Any]) -> bool:
    return bool(
        not str(payload.get("songUrl") or "").strip()
        and str(payload.get("libraryExportStatus") or "").strip().lower()
        in {"pending", "retry-needed"}
    )


def latest_result_target() -> tuple[str, str]:
    """返回最近结果链接和不可打开时的人话原因。

    最新作品仍在同步歌曲页时必须短路，不能回落裸 audioUrl，更不能继续
    打开上一首歌让客户误以为本单结果错位。
    """
    with job_lock:
        summary = current_job.summary_snapshot() if current_job else {}
    if _result_page_pending(summary):
        return "", "歌曲页面仍在同步，生成后会自动打开，请稍后再试。"
    url = str(summary.get("songUrl") or summary.get("audioUrl") or summary.get("projectUrl") or "").strip()
    if url:
        return url, ""
    for item in history_items():
        if item.get("status") == "success":
            if _result_page_pending(item):
                return "", "歌曲页面仍在同步，生成后会自动打开，请稍后再试。"
            url = str(item.get("songUrl") or item.get("audioUrl") or item.get("projectUrl") or "").strip()
            if url:
                return url, ""
    return "", ""


def latest_result_url() -> str:
    return latest_result_target()[0]


def start_power_guard(pid: int) -> Optional[subprocess.Popen[Any]]:
    """任务运行时防止 macOS 因空闲进入睡眠；物理合盖仍由 macOS 决定，界面会明确提醒。"""
    if compat.IS_WINDOWS:
        return compat.WindowsPowerGuard(pid) if pid > 0 else None  # type: ignore[return-value]
    caffeinate = Path("/usr/bin/caffeinate")
    if sys.platform != "darwin" or not caffeinate.exists() or pid <= 0:
        return None
    try:
        return subprocess.Popen(
            [str(caffeinate), "-i", "-m", "-w", str(pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as exc:
        log(f"[系统] 无法启用上传防休眠：{exc}")
        return None


def stop_power_guard(proc: Optional[subprocess.Popen[Any]]) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=2)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def stop_current_job(reason: str = "软件正在退出") -> bool:
    """终止当前上传子进程，避免主窗口退出后留下无界面的孤儿任务。"""
    with job_lock:
        job = current_job
    if not job or not job.running:
        return False
    job.stop_auto_retry()
    # 子进程已退出但 reader 仍在写最终历史时，任务依然占用清理/上传权，
    # 但已没有可终止的进程；不要把一次无效 kill 误报成“已停止”。
    if job.proc.poll() is not None:
        return False
    job.append(f"\n[停止] {reason}，正在终止上传进程...\n")
    try:
        compat.terminate_process_tree(job.proc, signal.SIGTERM)
    except Exception:
        try:
            job.proc.terminate()
        except Exception:
            pass
    stop_power_guard(job.power_guard)
    return True


def shutdown_owned_server(server: Optional[ThreadingHTTPServer]) -> None:
    """由桌面壳在主窗口关闭时清理自己拥有的后台。"""
    global _app_closing, _app_shutdown_lease_id, _app_shutdown_deadline
    with _DOWNLOAD_ACTIVITY_LOCK:
        if stem_activity_busy():
            from stem_jobs import JobError
            raise JobError("STEM_BUSY", "分轨任务仍在处理或保存，请等当前步骤完成后再退出。")
        was_closing = _app_closing
        _app_closing = True
        _app_shutdown_lease_id = ""
        _app_shutdown_deadline = 0.0
        manager = _download_manager
    # Closing prevents new reservations. Release the shared activity lock
    # before waiting on job/export locks so an in-flight start can unwind.
    jobs = getattr(server, "stem_jobs", None) if server is not None else None
    try:
        if jobs is not None:
            jobs.close()
        exports = getattr(server, "stem_exports", None) if server is not None else None
        if exports is not None:
            exports.clear()
    except Exception:
        # jobs.close() 可能先把 closed 置位再抛异常。只要真正的
        # server shutdown 尚未开始，就必须恢复接单状态，避免永久假退出。
        with _DOWNLOAD_ACTIVITY_LOCK:
            _app_closing = was_closing
        raise
    stop_current_job("软件已退出")
    if manager is not None:
        manager.shutdown()
    if _suno_library_manager is not None:
        _suno_library_manager.shutdown()
    if server is not None:
        try:
            server.shutdown()
        except Exception:
            pass
        try:
            server.server_close()
        except Exception:
            pass
    _remove_runtime_instance()


def app_env() -> dict[str, str]:
    env = dict(os.environ)
    # 正式包只优先使用 Resources/bin；开发环境原 PATH 仅留作源码调试兜底。
    # 不能把 Homebrew 放在包内工具前面，否则开发机与客户机实际运行组件不同。
    bundled_bin = str(RESOURCE_ROOT.parent / "bin")
    env["PATH"] = ":".join([bundled_bin, "/usr/bin", "/bin", "/usr/sbin", "/sbin", env.get("PATH", "")])
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["SUNO_APP_ROOT"] = str(DATA_ROOT)
    env["SUNO_TOKEN_FILE"] = str(TOKEN_FILE)
    return env


def sanitize_filename(name: str) -> str:
    name = Path(name or "audio").name
    name = re.sub(r"[^\w.\- \u4e00-\u9fff]+", "_", name, flags=re.UNICODE).strip(" .")
    return name or "audio"


# [2026-07-19 体验修复] 常见默认浏览器的 bundle id → 显示名映射。
_BROWSER_BUNDLE_NAMES = {
    "com.apple.safari": "Safari",
    "com.google.chrome": "Google Chrome",
    "com.microsoft.edgemac": "Microsoft Edge",
    "company.thebrowser.browser": "Arc",
    "org.mozilla.firefox": "Firefox",
    "com.brave.browser": "Brave",
    "com.vivaldi.vivaldi": "Vivaldi",
    "com.operasoftware.opera": "Opera",
}
_DEFAULT_BROWSER_CACHE: dict[str, Any] = {"at": 0.0, "name": ""}
_INSTALLED_LOGIN_BROWSER_CACHE: dict[str, Any] = {"at": 0.0, "names": None}


def default_browser_name() -> str:
    """读 macOS 默认浏览器（https scheme 的 handler），返回显示名；读不到返回空串。
    结果缓存 60 秒，/api/status 高频轮询不会反复读 plist。"""
    now = time.time()
    if _DEFAULT_BROWSER_CACHE["name"] and now - float(_DEFAULT_BROWSER_CACHE["at"]) < 60:
        return str(_DEFAULT_BROWSER_CACHE["name"])
    name = ""
    if compat.IS_WINDOWS:
        name = compat.default_browser_name()
        _DEFAULT_BROWSER_CACHE["at"] = now
        _DEFAULT_BROWSER_CACHE["name"] = name
        return name
    plist = Path.home() / "Library/Preferences/com.apple.LaunchServices/com.apple.launchservices.secure.plist"
    try:
        out = subprocess.run(
            ["plutil", "-convert", "json", "-o", "-", str(plist)],
            capture_output=True, text=True, timeout=5,
        )
        data = json.loads(out.stdout or "{}")
        for handler in data.get("LSHandlers") or []:
            if str(handler.get("LSHandlerURLScheme") or "").lower() == "https":
                bundle = str(handler.get("LSHandlerRoleAll") or "").strip()
                if bundle:
                    name = _BROWSER_BUNDLE_NAMES.get(bundle.lower(), bundle.rsplit(".", 1)[-1])
                break
    except Exception:
        pass
    _DEFAULT_BROWSER_CACHE["at"] = now
    _DEFAULT_BROWSER_CACHE["name"] = name
    return name


def browser_application_installed(name: str) -> bool:
    """只检查应用是否已安装，不启动浏览器。"""
    if name not in SUPPORTED_GOOGLE_LOGIN_BROWSERS:
        return False
    if compat.IS_WINDOWS:
        return bool(compat.browser_executable(name))
    try:
        result = subprocess.run(
            ["/usr/bin/open", "-Ra", name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
        return result.returncode == 0
    except Exception:
        return False


def installed_google_login_browsers() -> list[str]:
    """返回本机真正可用的 Chrome / Edge，结果缓存 60 秒。"""
    now = time.monotonic()
    cached = _INSTALLED_LOGIN_BROWSER_CACHE.get("names")
    if isinstance(cached, list) and now - float(_INSTALLED_LOGIN_BROWSER_CACHE["at"]) < 60:
        return list(cached)
    names = [
        name for name in ("Google Chrome", "Microsoft Edge")
        if browser_application_installed(name)
    ]
    _INSTALLED_LOGIN_BROWSER_CACHE["at"] = now
    _INSTALLED_LOGIN_BROWSER_CACHE["names"] = list(names)
    return names


def _browser_family_for_name(name: str) -> str:
    for family, app_name in _BROWSER_FAMILY_APP_NAMES.items():
        if app_name == name:
            return family
    return ""


def google_login_browser_status() -> dict[str, Any]:
    default_name = default_browser_name()
    installed = installed_google_login_browsers()
    # 若 Chrome / Edge 已经是系统默认浏览器，它必然存在；即使 LaunchServices
    # 的只读探针偶发失败，也不能把客户误判为“未安装”。
    if default_name in SUPPORTED_GOOGLE_LOGIN_BROWSERS and default_name not in installed:
        installed.insert(0, default_name)
    previous = connected_browser_name()
    if previous in installed:
        name = previous
    elif default_name in installed:
        name = default_name
    elif "Google Chrome" in installed:
        name = "Google Chrome"
    elif "Microsoft Edge" in installed:
        name = "Microsoft Edge"
    else:
        name = ""
    return {
        "name": name,
        "family": _browser_family_for_name(name),
        "defaultName": default_name,
        "installed": installed,
        "supported": bool(name),
        "message": "" if name else UNSUPPORTED_GOOGLE_LOGIN_MESSAGE,
    }


def connected_browser_family() -> str:
    """返回当前已配对 Google 登录所在的浏览器家族。

    只读取本机私有登录文件里的 ``chrome`` / ``edge`` 两个非敏感枚举；
    邮箱内置登录或旧版没有记录时返回空串，继续使用系统默认浏览器。
    """
    data = read_json(TOKEN_FILE, {}) or {}
    if str(data.get("authKind") or "") != "paired-browser":
        return ""
    return _normalize_browser_family(data.get("browserFamily"))


def connected_browser_name() -> str:
    return _BROWSER_FAMILY_APP_NAMES.get(connected_browser_family(), "")


def _browser_client_key(client_id: Any) -> str:
    value = str(client_id or "").strip().lower()
    if not login_security.CLIENT_ID_RE.fullmatch(value):
        return ""
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def connected_browser_client_key() -> str:
    data = read_json(TOKEN_FILE, {}) or {}
    if str(data.get("authKind") or "") != "paired-browser":
        return ""
    value = str(data.get("browserClientKey") or "").strip().lower()
    return value if re.fullmatch(r"[0-9a-f]{64}", value) else ""


def _safe_suno_song_url(url: Any) -> str:
    value = str(url or "").strip()
    try:
        parsed = urllib.parse.urlparse(value)
    except Exception:
        return ""
    if parsed.scheme != "https" or parsed.hostname not in {"suno.com", "www.suno.com"}:
        return ""
    match = re.fullmatch(r"/song/([0-9A-Za-z_-]+)", parsed.path.rstrip("/"))
    if match:
        return f"https://suno.com/song/{match.group(1)}"
    return ""


def _paired_profile_recently_polling(target: str) -> bool:
    with _browser_result_condition:
        seen = _paired_helper_polls.get(target)
    return bool(seen and time.monotonic() - seen <= _PAIRED_HELPER_LIVE_SECONDS)


def _refresh_connected_login(timeout_sec: float = 25, *, open_browser: bool = False) -> dict[str, Any]:
    """Refresh only the currently bound login; concurrent requests share a job.

    ``open_browser`` 只在客户点“恢复 Suno 连接”时使用：已配对的浏览器里没有开着
    Suno 页面时，续期命令没人接收。此时先在同一浏览器打开 Suno 首页（不带任何
    票据或凭据），由已配对助手按原有流程回传新登录状态，再等待结果。
    """
    data = read_json(TOKEN_FILE, {}) or {}
    if TOKEN_CAPTURE_BLOCK_FILE.exists():
        return {"ok": False, "reason": "disconnected", "message": "请在软件中重新连接 Suno。"}
    if data.get("authKind") != "paired-browser":
        if _token_refresh_callback is None:
            return {"ok": False, "reason": "no-refresh-source", "message": "请重新连接 Suno 账号。"}
        result = _token_refresh_callback(timeout_sec=timeout_sec)
        return result if isinstance(result, dict) else {"ok": bool(result)}
    target = connected_browser_client_key()
    if not target:
        return {"ok": False, "reason": "not-current-browser"}
    helper_version = _browser_bridge.helper_version_for_key(target)
    if "refresh-login" not in login_security.helper_capabilities(helper_version):
        # 0.7.3 silently ignores this command. Do not occupy the command slot
        # or wait 25 seconds, and never clear an otherwise usable login.
        return {
            "ok": False,
            "reason": "helper-refresh-unsupported" if helper_version else "helper-capabilities-unknown",
            "message": (
                "当前登录助手不支持自动续期；原连接已保留。请在 Suno 网页刷新后，从风聆重新连接；建议更新登录助手。"
                if helper_version else
                "尚未确认当前登录助手的续期能力，原连接已保留。请保持 Suno 页面打开，从风聆重新连接一次。"
            ),
        }
    opened_browser = False
    wait_limit = 25.0
    if open_browser and not _paired_profile_recently_polling(target):
        family = connected_browser_family()
        if family and open_url("https://suno.com/", preferred_browser_family=family,
                               allow_default_fallback=False, helper_profile=True):
            opened_browser = True
            # 浏览器冷启动、页面加载和助手首次回传需要更长时间。
            wait_limit = _REFRESH_OPEN_BROWSER_WAIT_SECONDS
            timeout_sec = max(timeout_sec, wait_limit)
    with _browser_result_condition:
        if (_browser_refresh_command.get("target") != target
                or time.monotonic() >= _browser_refresh_command.get("deadline", 0)):
            _browser_refresh_command.clear()
            _browser_refresh_command.update({
                "id": uuid.uuid4().hex, "target": target, "oldToken": data.get("token"),
                "event": threading.Event(), "delivered": False, "lastDeliveredAt": 0.0,
                "deadline": time.monotonic() + min(wait_limit, max(0, timeout_sec)),
            })
        job = dict(_browser_refresh_command)
        _browser_result_condition.notify_all()
    job["event"].wait(max(0, job["deadline"] - time.monotonic()))
    current = read_json(TOKEN_FILE, {}) or {}
    ok = bool(
        not TOKEN_CAPTURE_BLOCK_FILE.exists()
        and current.get("authKind") == "paired-browser"
        and current.get("browserClientKey") == target
        and current.get("accountSubject") == data.get("accountSubject")
        and suno_session.advances(str(current.get("token") or ""), str(job["oldToken"] or ""))
        and _valid_login_token(str(current.get("token") or ""))[0]
    )
    with _browser_result_condition:
        if _browser_refresh_command.get("id") == job["id"]:
            _browser_refresh_command.clear()
    browser_name = _BROWSER_FAMILY_APP_NAMES.get(connected_browser_family(), "") or "浏览器"
    if ok:
        message = "登录已续期。"
    elif opened_browser:
        message = (f"已在 {browser_name} 打开 Suno，但还没收到新的登录状态。请看一下打开的 Suno 页面右上角是否已登录；"
                   f"如果 {browser_name} 有多个用户，请切到当初连接风聆的那个用户窗口，再点一次「恢复 Suno 连接」。"
                   "还不行就点「清除旧连接」，再点「连接 Suno 账号」→「Google 登录」重连一次，卡密和上传历史都保留。")
    else:
        message = "未收到浏览器的新登录状态，请保持 Suno 页面打开；若仍失败，请在软件中重新连接。"
    return {"ok": ok, "reason": "refreshed" if ok else "browser-refresh-unavailable",
            "openedBrowser": opened_browser, "message": message}


def _queue_browser_result_command(url: str) -> tuple[str, Optional[threading.Event]]:
    """把歌曲页交给当前已配对浏览器 Profile；队列只存内存且短时有效。"""
    safe_url = _safe_suno_song_url(url)
    target = connected_browser_client_key()
    if not safe_url or not target:
        return "", None
    command_id = uuid.uuid4().hex
    event = threading.Event()
    with _browser_result_condition:
        previous = _browser_result_command.get("event")
        if isinstance(previous, threading.Event):
            # 告诉旧等待者“是谁接管了”。同一 URL 是重复点击，可直接去重；
            # 不同 URL 是两个真实请求，旧调用必须回退到已配对浏览器家族打开，
            # 不能因为队列只有一个槽位就把第一首歌静默吞掉。
            setattr(previous, "_fengling_superseded_url", safe_url)
            previous.set()
        _browser_result_command.clear()
        _browser_result_command.update({
            "id": command_id,
            "url": safe_url,
            "target": target,
            "expiresAt": time.time() + _RESULT_COMMAND_TTL_SECONDS,
            "delivered": False,
            "event": event,
            "acknowledged": False,
        })
        # content script 使用长轮询等待结果；新命令入队后立即唤醒，避免每秒
        # 轮询制造日志和延迟。
        _browser_result_condition.notify_all()
    return command_id, event


def _next_browser_result_command(
    client_id: Any, *, wait_seconds: float = 0.0, stem_bridge=None,
    stem_account="", helper_capabilities=None,
) -> dict[str, str]:
    target = _browser_client_key(client_id)
    if not target:
        return {}
    with _browser_result_condition:
        _paired_helper_polls[target] = time.monotonic()
    can_refresh = "refresh-login" in login_security.helper_capabilities(
        _browser_bridge.helper_version_for_key(target)
    )
    deadline = time.monotonic() + max(
        0.0, min(float(wait_seconds or 0.0), _RESULT_LONG_POLL_MAX_SECONDS)
    )
    with _browser_result_condition:
        while True:
            if (stem_bridge is not None and
                    _stem_web_context() == (target, stem_account)):
                action = stem_bridge.next_action(target, stem_account, helper_capabilities)
                if action:
                    if compat.IS_WINDOWS and _browser_result_command.get("stemWarmup"):
                        # 付费命令已发出：暂缓用的歌曲页命令到此为止，不再迟到地再打开一次页面。
                        _browser_result_command.clear()
                    return action
                if (compat.IS_WINDOWS and can_refresh
                        and stem_bridge._warmup_refresh_due(target, stem_account)):
                    # Windows：歌曲页已确认打开，但还没同步到够用的登录（例如页面没跳转、
                    # 或只带来快过期的 Cookie）。请这个 Profile 立即强制同步一次登录：
                    # 不扣费、不点任何按钮，也不动续期用的 _browser_refresh_command。
                    return {"commandId": uuid.uuid4().hex, "kind": "refresh-login"}
            refresh_now = time.monotonic()
            refresh_redelivery_due = (
                not _browser_refresh_command.get("delivered")
                or refresh_now - float(_browser_refresh_command.get("lastDeliveredAt") or 0.0) >= 2.0
            )
            if (can_refresh and _browser_refresh_command.get("target") == target
                    and refresh_redelivery_due
                    and refresh_now < _browser_refresh_command.get("deadline", 0)):
                _browser_refresh_command["delivered"] = True
                _browser_refresh_command["lastDeliveredAt"] = refresh_now
                return {"commandId": _browser_refresh_command["id"], "kind": "refresh-login"}
            if _browser_result_command:
                if time.time() > float(_browser_result_command.get("expiresAt") or 0):
                    _browser_result_command.clear()
                elif hmac.compare_digest(
                    target, str(_browser_result_command.get("target") or "")
                ) and not _browser_result_command.get("delivered"):
                    # 同一 Profile 中可能同时有多个 Suno 标签页长轮询。
                    # 一条命令只允许一个标签页领取；若它未 ACK，5 秒后
                    # App 再回退到同浏览器家族，不做会导致多页抢焦点的重投。
                    _browser_result_command["delivered"] = True
                    return {
                        "commandId": str(_browser_result_command.get("id") or ""),
                        "kind": "open-song",
                        "url": str(_browser_result_command.get("url") or ""),
                    }
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {}
            if compat.IS_WINDOWS and stem_bridge is not None:
                # Windows：暂缓的付费分轨命令到点就能发，到点醒来接单，不必等下一轮。
                due = stem_bridge._warmup_wait(target, stem_account)
                if due is not None and due > 0:
                    remaining = min(remaining, due + 0.01)
            _browser_result_condition.wait(remaining)


def _ack_browser_result_command(client_id: Any, command_id: Any, stem_bridge=None) -> bool:
    target = _browser_client_key(client_id)
    supplied = str(command_id or "").strip().lower()
    with _browser_result_condition:
        if not target or not supplied or not _browser_result_command:
            return False
        if not hmac.compare_digest(target, str(_browser_result_command.get("target") or "")):
            return False
        if not hmac.compare_digest(supplied, str(_browser_result_command.get("id") or "")):
            return False
        event = _browser_result_command.get("event")
        _browser_result_command["acknowledged"] = True
        if isinstance(event, threading.Event):
            event.set()
        if stem_bridge is not None and _browser_result_command.get("stemWarmup"):
            # Windows：助手已打开分轨歌曲页（不扣费）。只调整那条付费命令何时发出。
            stem_bridge._warmup_opened(target, supplied)
        _browser_result_condition.notify_all()
        return True


def _stem_web_context():
    """Current verified local owner only; never return login tokens to the UI."""
    return connected_browser_client_key(), _stem_local_owner()


def _stem_warmup_slot_busy() -> bool:
    """Caller holds _browser_result_condition. Upload's open-result owns a live slot."""
    return bool(_browser_result_command
                and time.time() <= float(_browser_result_command.get("expiresAt") or 0)
                and not _browser_result_command.get("stemWarmup"))


def _queue_stem_web_with_warmup(bridge, prepared, target, account):
    """Windows：先用不扣费的 open-song 在已配对 Profile 打开这首歌，付费命令暂缓。

    登录助手 0.7.8 的自动提交每条命令只跑一次、等待时间固定；付费命令落在要从头
    加载的歌曲页上时常静默放弃。页面先打开、重新同步过登录，再发出唯一那一条付费
    命令（StemWebBridge 计时、封顶）。上传正占着结果页槽位时不打扰它，按原样直接发。
    """
    from stem_web_bridge import WARMUP_TOTAL
    with _browser_result_condition:
        if _stem_warmup_slot_busy():
            return bridge.queue(prepared, target, account)
        prior = bridge.status(prepared.get("taskId"), target, account).get("generation")
        song = uuid.uuid4().hex
        handoff = bridge.queue(prepared, target, account, warmup_song=song)
        if handoff.get("warmup") and handoff.get("generation") != prior:
            previous = _browser_result_command.get("event")
            url = "https://suno.com/song/" + str(prepared.get("songId") or "")
            if isinstance(previous, threading.Event):
                setattr(previous, "_fengling_superseded_url", url)
                previous.set()
            _browser_result_command.clear()
            _browser_result_command.update({
                "id": song, "url": url, "target": target,
                # 与付费命令的总等待一样长：浏览器晚点开始长轮询也还能先打开歌曲页。
                "expiresAt": time.time() + WARMUP_TOTAL,
                "delivered": False, "event": threading.Event(), "acknowledged": False,
                "stemWarmup": True,
            })
            _browser_result_condition.notify_all()
        return handoff


def _stem_warmup_login_synced(server, client_id: str, subject: str, token: str) -> None:
    """Windows：歌曲页确认打开后，同一浏览器 Profile 又同步了一次登录。

    助手会把刚同步的这个 Token 当作页面自己的登录，剩余不足 30 秒就静默拒收
    付费命令，所以把它的到期时间一起交给 StemWebBridge 判断够不够用。
    """
    bridge = getattr(server, "stem_web_handoff", None)
    target = _browser_client_key(client_id)
    if not compat.IS_WINDOWS or bridge is None or not target or not subject:
        return
    try:
        expires_at = suno_session.numeric_date(_jwt_claims(token).get("exp"))
        changed = bridge._warmup_login_synced(target, subject, expires_at)
    except Exception:
        return  # 只影响付费命令何时发出；绝不能让登录回传失败
    if changed:
        with _browser_result_condition:
            _browser_result_condition.notify_all()


def _stem_web_status(server, payload):
    bridge = getattr(server, "stem_web_handoff", None)
    payload["webHandoffEnabled"] = bridge is not None
    if bridge is not None:
        target, account = _stem_web_context()
        payload["webHandoffAvailable"] = bridge.available(target, account)
        payload["webHandoffCanAutoSubmit"] = bridge.can_auto_submit(target, account)
        payload["webHandoffManualOnly"] = compat.IS_WINDOWS and payload.get("webSubmission") == "manual"
        if compat.IS_WINDOWS:
            # Windows 界面：风聆自动提交一次的提醒，以及用提交开始时间认出这次的结果。
            payload["webHandoffWindows"] = True
            payload["webHandoffBrowser"] = {"edge": "Edge", "chrome": "Chrome"}.get(connected_browser_family(), "")
        payload["webHandoff"] = bridge.status(payload.get("currentTaskId"), target, account)
        payload["webHandoffHelperMessage"] = current_helper_compatibility()["features"]["webStems"]["message"]
        # Suno 2026-11 改版后，0.7.5 及更早的助手认不出新的歌曲菜单，只能手动点分轨。
        # 只用于界面提示，不参与提交闸门；版本未知时不提示。
        helper_version = str(browser_helper_capability_report(
            target=target, account=account).get("bridgeRecordedVersion") or "")
        payload["webHelperUiOutdated"] = bool(
            helper_version and not _version_at_least(helper_version, STEM_WEB_UI_HELPER_VERSION))
    return payload


def _stem_web_post(server, jobs, path, payload):
    category = _STEM_REQUEST_ROUTES.get(path)
    if not compat.IS_WINDOWS or not category or not category.startswith("web_"):
        return _stem_web_action(server, jobs, path, payload)
    started = time.monotonic()
    outcome = "error"
    try:
        result = _stem_web_action(server, jobs, path, payload)
        outcome = "ok"
        return result
    finally:
        # Fixed categories only. Never include request bodies, URLs or credentials.
        try:
            elapsed = int((time.monotonic() - started) * 1000)
            log(f"[STEM_WEB] request={category} outcome={outcome} elapsedMs={elapsed}")
        except OSError:
            pass


def _stem_web_action(server, jobs, path, payload):
    from stem_jobs import JobError
    bridge = getattr(server, "stem_web_handoff", None)
    if bridge is None:
        raise JobError("WEB_TRIAL_DISABLED", "网页分轨协作尚未在此版本开放。")
    target, account = _stem_web_context()
    if not target or not account:
        raise JobError("WEB_BROWSER_REQUIRED", "请先在此测试版中连接 Suno 浏览器登录。")
    if path == "/api/stems/web/prepare":
        bridge.require_available(target, account)
        if payload.get("reopen") is True:
            state = jobs.snapshot()
            if not state.get("webHandoffPending") or payload.get("taskId") != state.get("currentTaskId"):
                raise JobError("TASK_NOT_FOUND", "原协作任务已变化，请重新检测状态。")
        if payload.get("confirmed") is not True:
            raise JobError("CONFIRM_COST", "请先确认本次官网分轨可能按 Suno 规则消耗积分。")
        auto_submit = (bridge.can_auto_submit(target, account)
                       and not (compat.IS_WINDOWS and payload.get("manual") is True))
        result = jobs.prepare_web_handoff(payload.get("url", ""), mode=payload.get("mode", "lead_vocal"),
                                          auto_submit=auto_submit, confirmed=True)
        # Preparation may perform network reads. Re-check the owner before
        # handing anything to a browser; a changed owner keeps its own fence.
        with _login_state_lock:
            if _stem_web_context() != (target, account):
                raise JobError("ACCOUNT_CHANGED", "Suno 账号已变化，原歌曲记录已保留，请回原账号核对。")
            if (compat.IS_WINDOWS and bridge.require_single_submit and payload.get("reopen") is not True
                    and result.get("webAutomation") == "submit"):
                result["webHandoff"] = _queue_stem_web_with_warmup(bridge, result, target, account)
            else:
                result["webHandoff"] = bridge.queue(result, target, account, reopen=payload.get("reopen") is True)
        with _browser_result_condition:
            _browser_result_condition.notify_all()
        result.pop("submitNonce", None)
        automation = result.pop("webAutomation", None)
        message = {
            "monitor": "已安排打开官网，核对原任务结果。",
            "submit": "已通知登录助手打开官网，等待提交确认。",
        }.get(automation, "已通知登录助手打开官网，请在官网核对或完成分轨。")
        return dict(result, ok=True, message=message)
    if path == "/api/stems/web/results":
        return dict(jobs.list_web_results(payload.get("taskId")), ok=True)
    if path == "/api/stems/web/import":
        result = jobs.import_web_result(payload.get("taskId"), payload.get("bankId"))
        bridge.complete(payload.get("taskId"), target, account)
        return _stem_web_status(server, result)
    raise JobError("WEB_ROUTE_INVALID", "网页分轨操作无效。")


def _open_result_in_paired_profile(
    url: str, wait_seconds: float = _RESULT_PROFILE_ACK_WAIT_SECONDS
) -> bool:
    command_id, event = _queue_browser_result_command(url)
    if not command_id or event is None:
        return False
    event.wait(max(0.1, float(wait_seconds)))
    superseded_url = str(getattr(event, "_fengling_superseded_url", "") or "")
    if superseded_url:
        # 返回 True 代表本次已经由同 URL 的新命令接管；不同 URL 返回 False，
        # 让 open_result_url 对本次原 URL 走同浏览器家族兜底。
        return hmac.compare_digest(_safe_suno_song_url(url), superseded_url)
    with _browser_result_lock:
        current_id = str(_browser_result_command.get("id") or "")
        if current_id and current_id != command_id:
            return False
        acknowledged = bool(
            current_id == command_id
            and _browser_result_command.get("acknowledged")
        )
        if current_id == command_id:
            _browser_result_command.clear()
    return acknowledged


def browser_helper_store_url() -> str:
    """只接受正式 Chrome Web Store 详情页；空占位或其它地址一律不打开。"""
    return _normalize_browser_helper_store_url(
        getattr(channel_config, "BROWSER_HELPER_STORE_URL", "")
    )


def browser_helper_install_mode() -> str:
    """返回唯一有效的助手分发模式；配置冲突时拒绝猜测或静默降级。"""
    mode = str(getattr(channel_config, "BROWSER_HELPER_MODE", "bundled") or "").strip().lower()
    store_url = browser_helper_store_url()
    if mode == "bundled" and not store_url:
        return "bundled"
    if mode == "store" and store_url:
        return "store"
    return "unavailable"


def _jwt_claims(token: str) -> dict[str, Any]:
    """只做结构解析；Token 的真实性最终仍由 Suno API 校验。"""
    return suno_session.claims(token)


def _valid_login_token(token: str, min_ttl_seconds: int = 30) -> tuple[bool, str]:
    """兼容新旧身份字段，拒绝访客、opaque Cookie 和即将过期的状态。"""
    return suno_session.validate(token, min_ttl_seconds, now=time.time())


def _jwt_account_label(token: str) -> str:
    """从 Suno JWT 提取账号标识（优先邮箱脱敏，其次用户名，最后用户ID尾号）。
    用于界面明确显示"本次上传用的是哪个账号"；解不出返回空串。"""
    try:
        claims = _jwt_claims(token)
        email = str(
            claims.get("https://suno.ai/claims/email") or claims.get("suno.com/claims/email") or ""
        ).strip()
        if email and "@" in email:
            name, _, domain = email.partition("@")
            masked = (name[:2] + "***") if len(name) > 2 else (name + "***")
            return f"{masked}@{domain}"
        handle = str(claims.get("suno/username") or claims.get("suno/handle") or "").strip()
        if handle:
            return handle
        sub = suno_session.subject(claims)
        if sub:
            return f"账号尾号 {sub[-4:]}"
    except Exception:
        pass
    return ""


def _jwt_subject(token: str) -> str:
    """只取稳定账号 ID，用来阻止不同浏览器账号静默覆盖当前会话。"""
    return suno_session.subject(_jwt_claims(token))


def _token_account_conflict(existing: dict[str, Any], incoming_token: str) -> bool:
    current_sub = str(existing.get("accountSubject") or _jwt_subject(str(existing.get("token") or "")))
    incoming_sub = _jwt_subject(incoming_token)
    return bool(current_sub and incoming_sub and current_sub != incoming_sub)


def export_browser_extension() -> Path:
    """复制到持久目录，避免弹出 DMG 后扩展安装路径失效。"""
    if browser_helper_install_mode() == "store":
        raise RuntimeError(
            "当前版本只使用商店版登录助手，不能再安装或导出手动版，以免产生重复安装。"
        )
    status = google_login_browser_status()
    if not status["supported"]:
        raise RuntimeError(UNSUPPORTED_GOOGLE_LOGIN_MESSAGE)
    source = Path(__file__).resolve().parent / "browser-extension"
    if not (source / "manifest.json").exists():
        raise RuntimeError("安装包内缺少浏览器登录助手，请重新下载最新版。")
    target = DATA_ROOT / "browser-extension"
    shutil.rmtree(target, ignore_errors=True)
    shutil.copytree(source, target)
    try:
        if compat.IS_WINDOWS:
            compat.reveal_in_folder(target / "manifest.json")
        else:
            subprocess.Popen(["/usr/bin/open", "-R", str(target / "manifest.json")])
    except Exception:
        open_path(target)
    open_browser_extension_manager(str(status.get("name") or ""))
    return target


def open_browser_helper_store() -> str:
    status = google_login_browser_status()
    if not status["supported"]:
        raise RuntimeError(UNSUPPORTED_GOOGLE_LOGIN_MESSAGE)
    url = browser_helper_store_url()
    if not url:
        raise RuntimeError("登录助手商店页面正在准备，请先选择邮箱登录。")
    if not open_url(
        url,
        preferred_browser_family=str(status.get("family") or ""),
        allow_default_fallback=False,
        helper_profile=True,
    ):
        raise RuntimeError("无法打开登录助手商店页面，请检查浏览器后重试。")
    return url


def install_browser_helper() -> dict[str, Any]:
    """按构建时唯一模式打开助手安装入口，绝不同时启动商店与内置流程。"""
    mode = browser_helper_install_mode()
    if mode == "store":
        helper = browser_helper_status()
        url = open_browser_helper_store()
        status = google_login_browser_status()
        edge_hint = (
            "Edge 可能先提示允许来自其他商店的扩展，请按页面提示允许后再安装。"
            if str(status.get("family") or "") == "edge"
            else ""
        )
        migration_hint = ""
        if helper.get("migrationRequired") or helper.get("duplicateDetected"):
            migration_hint = (
                "已打开商店页。安装商店版后，请回到软件点“打开扩展管理页，删除旧助手”，"
                "只保留商店版；"
            )
        return {
            "mode": "store",
            "url": url,
            "message": (
                migration_hint
                + ("已在当前浏览器打开登录助手商店页面。" if not migration_hint else "")
                + edge_hint
                + "首次安装需要您在浏览器确认添加。安装完成后回到风聆，点“已安装，继续连接 Suno”；"
                + "请使用安装助手的同一个浏览器个人资料，不必关闭 VPN，也无需重新安装风聆。"
            ),
        }
    if mode == "bundled":
        target = export_browser_extension()
        return {
            "mode": "bundled",
            "path": str(target),
            "message": (
                "已打开扩展管理页和登录助手文件夹。请开启开发者模式，点“加载已解压的扩展程序”，"
                "选择刚打开的文件夹；完成后回到风聆，点“已安装，继续连接 Suno”。"
                "请使用安装助手的同一个浏览器个人资料，无需刷新正在编辑的 Suno 页面。"
            ),
        }
    raise RuntimeError("登录助手安装配置不完整，请联系客服获取最新版。")


def open_browser_extension_manager(browser_name: str = "") -> bool:
    """打开本次 Google 登录实际使用的 Chromium 浏览器扩展页。

    正式登录范围只支持 Chrome / Edge；其它浏览器不再尝试加载扩展。
    """
    name = str(browser_name or google_login_browser_status().get("name") or "")
    choices = {
        "Google Chrome": ("Google Chrome", "chrome://extensions"),
        "Microsoft Edge": ("Microsoft Edge", "edge://extensions"),
    }
    choice = choices.get(name)
    if not choice:
        return False
    if compat.IS_WINDOWS:
        return compat.open_url_in_browser(choice[0], choice[1])
    try:
        subprocess.Popen(
            ["/usr/bin/open", "-a", choice[0], choice[1]],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except Exception:
        return False


# 2.8.1：很多人的 Chrome 里有好几个用户，登录助手只装在其中一个。macOS 的 open -a 会把
# 页面开到最后活动的用户，助手不在那里就连不上。这里只列出各用户的 Extensions 目录名，
# 找出装了商店版助手的用户；不读任何文件内容，不碰 Cookie 或 Preferences。
_BROWSER_PROFILE_ROOTS = {
    "chrome": Path.home() / "Library/Application Support/Google/Chrome",
    "edge": Path.home() / "Library/Application Support/Microsoft Edge",
}
if compat.IS_WINDOWS:
    _BROWSER_PROFILE_ROOTS = {
        family: root for family in ("chrome", "edge")
        if (root := compat.browser_profile_root(family)) is not None
    }
_BROWSER_PROFILE_DIR_RE = re.compile(r"^(?:Default|Profile \d{1,3})$")


def helper_profile_directory(family: str) -> str:
    """浏览器有多个用户、且恰好一个用户装了商店版助手时，返回它的目录名（如 Profile 2）。"""
    extension_id = _browser_helper_store_extension_id()
    root = _BROWSER_PROFILE_ROOTS.get(_normalize_browser_family(family))
    if not extension_id or root is None:
        return ""
    try:
        profiles = [item for item in root.iterdir()
                    if item.is_dir() and _BROWSER_PROFILE_DIR_RE.fullmatch(item.name)]
        with_helper = [item.name for item in profiles if (item / "Extensions" / extension_id).is_dir()]
    except OSError:
        return ""
    return with_helper[0] if len(profiles) > 1 and len(with_helper) == 1 else ""


def _run_open_command(cmd: list[str]) -> bool:
    """把 URL 交给 LaunchServices，并以退出码判断是否真的受理。"""
    try:
        completed = subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
    except Exception:
        return False
    return completed.returncode == 0


def open_url(
    url: str, *, preferred_browser_family: str = "",
    allow_default_fallback: bool = True, helper_profile: bool = False,
) -> bool:
    # 普通链接仍走 macOS 默认浏览器；Google 登录结果可显式绑定到完成配对的
    # Chrome / Edge，防止客户默认浏览器是 Safari 时跳到另一个 Suno 会话。
    # env SUNO_OPEN_URL_APP 仍是最高优先级的排障逃生门。
    override_app = (os.environ.get("SUNO_OPEN_URL_APP") or "").strip()
    if compat.IS_WINDOWS:
        return _open_url_windows(url, override_app, preferred_browser_family,
                                 allow_default_fallback, helper_profile)
    if override_app:
        # 显式排障覆盖不擅自改投其它浏览器，失败如实返回。
        return _run_open_command(["/usr/bin/open", "-a", override_app, url])

    preferred_app = _BROWSER_FAMILY_APP_NAMES.get(
        _normalize_browser_family(preferred_browser_family), ""
    )
    if preferred_app:
        # 连接页、助手商店页和恢复登录要开到装了助手的那个浏览器用户；
        # 找不到唯一的那个就照旧交给浏览器自己决定。
        profile = helper_profile_directory(preferred_browser_family) if helper_profile else ""
        if profile and _run_open_command(["/usr/bin/open", "-na", preferred_app, "--args",
                                          f"--profile-directory={profile}", url]):
            return True
        if _run_open_command(["/usr/bin/open", "-a", preferred_app, url]):
            return True
        if not allow_default_fallback:
            return False
        # 普通公开链接允许交给系统默认浏览器；登录票据和已配对账号的结果页
        # 会显式关闭此回落，绝不能因 Chrome/Edge 启动失败转投 Safari。
    return _run_open_command(["/usr/bin/open", url])


def _open_url_windows(url: str, override_app: str, preferred_browser_family: str,
                      allow_default_fallback: bool, helper_profile: bool) -> bool:
    """Windows 版 open_url：规则与 Mac 相同，只是换成直接启动 Chrome / Edge 程序。"""
    if override_app:
        return compat.open_url_in_browser(override_app, url)
    preferred_app = _BROWSER_FAMILY_APP_NAMES.get(
        _normalize_browser_family(preferred_browser_family), ""
    )
    if preferred_app:
        profile = helper_profile_directory(preferred_browser_family) if helper_profile else ""
        if profile and compat.open_url_in_browser(preferred_app, url, profile):
            return True
        if compat.open_url_in_browser(preferred_app, url):
            return True
        if not allow_default_fallback:
            return False
    return compat.open_url_default(url)


def open_result_url(url: str) -> bool:
    """优先让已配对扩展在原 Profile 内跳转，超时只回退到同一浏览器。

    浏览器页面被关闭、扩展刚更新或 Chrome 暂停后台脚本时，精确 Profile
    指令可能收不到。此时仍显式使用登录时记录的 Chrome/Edge，不交给系统
    默认浏览器，避免再次跳到 Safari；若该浏览器本身也打不开才如实失败。
    """
    paired_profile = bool(connected_browser_client_key())
    if _safe_suno_song_url(url) and paired_profile:
        if _open_result_in_paired_profile(url):
            return True
        family = connected_browser_family()
        if family and open_url(
            url,
            preferred_browser_family=family,
            allow_default_fallback=False,
        ):
            log("paired browser profile did not acknowledge; opened in paired browser family")
            return True
        log("paired browser profile and paired browser family could not open result")
        return False
    family = connected_browser_family()
    return open_url(
        url,
        preferred_browser_family=family,
        allow_default_fallback=not bool(family),
    )


def open_path(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if compat.IS_WINDOWS:
        compat.open_folder(path)
        return
    subprocess.Popen(["/usr/bin/open", str(path)])


def run_backend_json(args: list[str], timeout: int = 240) -> dict[str, Any]:
    proc = subprocess.run(
        [sys.executable, str(BACKEND), *args],
        cwd=str(RESOURCE_ROOT),
        env={**app_env(), "SUNO_NO_BROWSER_ON_UPLOAD": "1"},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    output = proc.stdout or ""
    if proc.returncode != 0:
        raise RuntimeError(output.strip() or f"后端退出码 {proc.returncode}")
    for line in reversed(output.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            data = json.loads(line)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    raise RuntimeError(output.strip() or "后端没有返回 JSON。")


def _jwt_exp_seconds(token: str) -> int:
    """解析 JWT 的 exp（过期时间戳，秒）。解不出返回 0。Clerk/Suno 的 session token 通常 60 秒过期。"""
    try:
        return int(_jwt_claims(token).get("exp") or 0)
    except Exception:
        return 0


def connect_guide_payload(status: dict[str, Any]) -> dict[str, Any]:
    """“连接 Suno”三步引导所需的只读事实；任何异常都退化为无引导，不影响状态接口。"""
    try:
        facts = dict(status)
        # 只看本次 Google 登录实际使用的浏览器：Chrome 和 Edge 各装一个商店助手不是“重复安装”。
        family = str((status.get("googleLoginBrowser") or {}).get("family") or "")
        if family:
            facts["browserHelper"] = browser_helper_status(browser_family=family)
        facts["helperKnown"] = bool(_browser_bridge.has_clients())
        facts["captureBlocked"] = TOKEN_CAPTURE_BLOCK_FILE.exists()
        skew = license_client.clock_skew_seconds() if license_client is not None else None
        facts["clockSkewSeconds"] = round(skew) if isinstance(skew, (int, float)) else None
        issue = _login_issues.current()
        guide = login_onboarding.connect_guide(facts, issue)
        return {"helperKnown": facts["helperKnown"], "captureBlocked": facts["captureBlocked"],
                "loginIssue": issue, "connectGuide": guide}
    except Exception as exc:
        log(f"connect guide unavailable: {type(exc).__name__}")
        return {}


def status_payload() -> dict[str, Any]:
    """/api/status 的基础负载。
    [2026-07-20] appVersion 是界面版本徽标的唯一数据源：前端只渲染这里下发的
    版本号，自身不硬编码；未来发版只改 APP_VERSION 一处即全界面生效。
    红线：这里只放版本号本身，绝不放 BUILD_RELEASE_ID 等任何渠道/发布标识。"""
    payload = {
        "ok": True,
        "appIdentity": "fengling-studio",
        "appVersion": APP_VERSION,
        "engineProtocol": 2,
        "instancePid": os.getpid(),
        "instanceId": INSTANCE_ID,
        "job": {"running": upload_job_running()},
        "rateLimit": upload_cooldown_status(),
        "browserHelper": browser_helper_status(),
        "googleLoginBrowser": google_login_browser_status(),
        "browserHelperInstallMode": browser_helper_install_mode(),
        "browserHelperStoreReady": browser_helper_install_mode() == "store",
        **token_status(),
    }
    payload["helperCompatibility"] = current_helper_compatibility(payload)
    payload.update(connect_guide_payload(payload))
    current_app = auto_updater.current_app_bundle(Path(__file__))
    marker = manual_upgrade.read_restart_marker(APP_VERSION, PORT, current_app)
    transaction_id = str(marker.get("transactionId") or "")
    if transaction_id:
        payload["updaterTransactionId"] = transaction_id
    payload["updateRecovery"] = update_recovery_status()
    return payload


_NATIVE_UI_READY = False
_native_activate_callback = None


def set_native_activate_callback(callback) -> None:
    global _native_activate_callback
    _native_activate_callback = callback


def runtime_identity_payload() -> dict[str, Any]:
    """仅供本机启动器校验的运行身份。

    给出不透明指纹以防止同版本旧进程被静默复用；绝不下发授权地址、
    BUILD_RELEASE_ID 或任何可读的分发信息。
    """
    payload = {
        "ok": True,
        "appIdentity": "fengling-studio",
        "appVersion": APP_VERSION,
        "engineProtocol": 2,
        "runtimeBuildFingerprint": channel_config.RUNTIME_BUILD_FINGERPRINT,
        "arch": platform.machine().lower(),
        "platform": "windows" if compat.IS_WINDOWS else "mac",
        "osVersion": compat.os_version_text() if compat.IS_WINDOWS else platform.mac_ver()[0],
        "instancePid": os.getpid(),
        "instanceId": INSTANCE_ID,
        "nativeUiReady": _NATIVE_UI_READY,
    }
    marker = manual_upgrade.read_restart_marker(APP_VERSION, PORT, auto_updater.current_app_bundle(Path(__file__)))
    if marker.get("transactionId"):
        payload["updaterTransactionId"] = str(marker["transactionId"])
    return payload


def token_status() -> dict[str, Any]:
    data = read_json(TOKEN_FILE, {}) or {}
    token = str(data.get("token") or "")
    account_subject = str(data.get("accountSubject") or _jwt_subject(token))
    auth_schema = int(data.get("authSchema") or 0)
    received_at = int(data.get("receivedAt") or 0)
    now_ms = int(time.time() * 1000)
    token_age_ms = max(0, now_ms - received_at) if received_at else 0
    # 优先用 JWT 自带的 exp 精确判断；解不出再退回"接收时间 + 阈值"的粗略估计
    exp_seconds = _jwt_exp_seconds(token)
    if exp_seconds:
        token_likely_expired = bool(token) and (now_ms / 1000) >= exp_seconds
    else:
        token_likely_expired = bool(token and received_at and token_age_ms > TOKEN_STALE_AFTER_MS)
    result_browser = (
        _BROWSER_FAMILY_APP_NAMES.get(_normalize_browser_family(data.get("browserFamily")), "")
        if str(data.get("authKind") or "") == "paired-browser"
        else ""
    )
    refresh_target = str(data.get("browserClientKey") or "")
    refresh_available = bool(token and account_subject and auth_schema >= 3
        and data.get("authKind") == "paired-browser"
        and not TOKEN_CAPTURE_BLOCK_FILE.exists()
        and _browser_bridge.account_matches_key(refresh_target, account_subject)
        and "refresh-login" in login_security.helper_capabilities(
            _browser_bridge.helper_version_for_key(refresh_target)))
    return {
        "token": bool(token),
        "tokenSource": data.get("tokenSource") or "",
        "receivedAt": received_at,
        "tokenAgeMs": token_age_ms,
        "tokenAgeMinutes": round(token_age_ms / 60000, 1) if token_age_ms else 0,
        "tokenLikelyExpired": token_likely_expired,
        "loginRefreshAvailable": refresh_available,
        "tokenExpiresAt": exp_seconds,
        "tokenStaleAfterMinutes": round(TOKEN_STALE_AFTER_MS / 60000, 1),
        "accountVerified": bool(token and account_subject and auth_schema >= 3),
        "authSchema": auth_schema,
        # 只下发登录方式枚举，供“连接 Suno”三步引导区分 Google 助手和邮箱登录。
        "authKind": (str(data.get("authKind") or "")
                     if token and str(data.get("authKind") or "") in {"paired-browser", "in-app"} else ""),
        # [2026-07-19 体验修复] ④⑤：界面要明确显示当前连接的是哪个 Suno 账号
        "accountLabel": _jwt_account_label(token) if token else "",
        # Google 登录结果固定回到完成配对的浏览器；旧版/邮箱登录才用默认浏览器。
        "resultBrowser": result_browser,
        "defaultBrowser": default_browser_name(),
    }


def ensure_upload_login() -> dict[str, Any]:
    """上传前预检登录；本地已判过期时先尝试内置登录窗静默刷新，失败则不启动耗时任务。"""
    status = token_status()
    if not status.get("token"):
        raise RuntimeError("请先连接 Suno 账号。")
    if not status.get("accountVerified"):
        raise RuntimeError("当前 Suno 登录状态来自旧版本或无法确认账号，请重新连接后再上传。")
    if not status.get("tokenLikelyExpired"):
        return status
    if status.get("token"):
        try:
            result = _refresh_connected_login(timeout_sec=25)
            if isinstance(result, dict) and result.get("ok"):
                status = token_status()
                if status.get("token") and not status.get("tokenLikelyExpired"):
                    return status
        except Exception as exc:
            log(f"[登录] 上传前自动刷新失败：{exc}")
    raise RuntimeError("Suno 登录已过期，请重新连接账号后再上传。")


def _preflight_ffmpeg() -> Path:
    """只信任正式 App 内置组件；源码调试环境才允许 PATH 兜底。"""
    bundled = RESOURCE_ROOT.parent / "bin" / compat.exe_name("ffmpeg")
    if bundled.is_file() and os.access(bundled, os.X_OK):
        return bundled
    candidate = shutil.which("ffmpeg")
    packaged = (compat.windows_install_root(RESOURCE_ROOT) is not None
                if compat.IS_WINDOWS else bool(_runtime_app_bundle()))
    if candidate and not packaged:
        return Path(candidate)
    raise UploadPreflightError(
        "RUNTIME_REPAIR_REQUIRED",
        "软件组件需要修复，请重新安装最新版后再试。",
        "reinstall",
        detail="bundled ffmpeg missing or not executable",
    )


def _check_runtime_once() -> Path:
    ffmpeg = _preflight_ffmpeg()
    cached_path = str(_PREFLIGHT_RUNTIME_CACHE.get("path") or "")
    checked_at = float(_PREFLIGHT_RUNTIME_CACHE.get("checkedAt") or 0.0)
    if cached_path == str(ffmpeg) and time.time() - checked_at < 6 * 60 * 60:
        return ffmpeg
    try:
        proc = subprocess.run(
            [str(ffmpeg), "-version"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=6,
            check=False,
        )
    except Exception as exc:
        raise UploadPreflightError(
            "RUNTIME_REPAIR_REQUIRED",
            "软件组件需要修复，请重新安装最新版后再试。",
            "reinstall",
            detail=repr(exc),
        ) from exc
    if proc.returncode != 0:
        raise UploadPreflightError(
            "RUNTIME_REPAIR_REQUIRED",
            "软件组件需要修复，请重新安装最新版后再试。",
            "reinstall",
            detail=(proc.stderr or b"").decode("utf-8", errors="replace")[-500:],
        )
    _PREFLIGHT_RUNTIME_CACHE.update({"path": str(ffmpeg), "checkedAt": time.time()})
    return ffmpeg


def _check_upload_disk(file_size: int = 0) -> None:
    DATA_ROOT.mkdir(parents=True, exist_ok=True)
    free = int(shutil.disk_usage(DATA_ROOT).free)
    # 原文件会在本机复制一份，后续还要生成无压缩处理文件。
    # 小文件至少预留 768MB；大文件按 4 倍+安全余量估算。
    needed = max(_PREFLIGHT_MIN_FREE_BYTES, max(0, int(file_size)) * 4 + 256 * 1024 * 1024)
    if free >= needed:
        return
    short_gb = max(0.1, (needed - free) / (1024 ** 3))
    raise UploadPreflightError(
        "DISK_SPACE_REQUIRED",
        f"电脑空间不足，请先清理至少 {short_gb:.1f} GB 后再试。",
        "clean-space",
        detail=f"free={free} needed={needed} fileSize={int(file_size)}",
    )


def _sniff_audio_container(audio_path: Path) -> str:
    """只读文件头识别常见容器，用于发现“只改后缀”的伪音频。"""
    try:
        with audio_path.open("rb") as handle:
            header = handle.read(64)
    except Exception:
        return ""
    if header.startswith(b"fLaC"):
        return "flac"
    if header.startswith(b"RIFF") and header[8:12] == b"WAVE":
        return "wav"
    if header.startswith(b"FORM") and header[8:12] in {b"AIFF", b"AIFC"}:
        return "aiff"
    if len(header) >= 12 and header[4:8] == b"ftyp":
        return "iso-bmff"
    if header.startswith(b"ID3") or (
        len(header) >= 2 and header[0] == 0xFF and (header[1] & 0xE0) == 0xE0
    ):
        return "mp3"
    return ""


def _check_audio_container_matches(audio_path: Path) -> None:
    expected = {
        ".mp3": "mp3",
        ".wav": "wav",
        ".m4a": "iso-bmff",
        ".aif": "aiff",
        ".aiff": "aiff",
        ".flac": "flac",
    }.get(audio_path.suffix.lower(), "")
    actual = _sniff_audio_container(audio_path)
    if expected and actual and expected != actual:
        raise UploadPreflightError(
            "AUDIO_CONTAINER_MISMATCH",
            "文件后缀和真实格式不一致，请从原软件重新导出音频后再试。",
            "replace-audio",
            detail=f"expected={expected} actual={actual}",
        )


def _check_audio_readable(audio_path: Path, ffmpeg: Path) -> None:
    try:
        if not audio_path.is_file() or audio_path.stat().st_size <= 0:
            raise OSError("empty or missing source")
        proc = subprocess.run(
            [
                str(ffmpeg), "-nostdin", "-v", "error", "-i", str(audio_path),
                "-map", "0:a:0", "-t", "0.25", "-f", "null", "-",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=15,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise UploadPreflightError(
            "AUDIO_CHECK_TIMEOUT",
            "这个音频读取超时，请重新导出后再试。",
            "replace-audio",
            detail="ffmpeg audio probe timed out",
        ) from exc
    except UploadPreflightError:
        raise
    except Exception as exc:
        raise UploadPreflightError(
            "AUDIO_UNREADABLE",
            "这个音频暂时无法读取，请重新下载或重新导出后再试。",
            "replace-audio",
            detail=repr(exc),
        ) from exc
    if proc.returncode != 0:
        detail = (proc.stderr or b"").decode("utf-8", errors="replace")[-800:]
        if re.search(r"matches no streams|does not contain any stream|stream map.*no streams", detail, re.I):
            raise UploadPreflightError(
                "AUDIO_NO_STREAM",
                "文件里没有检测到可用音轨，请重新导出为音频后再试。",
                "replace-audio",
                detail=detail,
            )
        raise UploadPreflightError(
            "AUDIO_UNREADABLE",
            "这个音频暂时无法读取，请重新下载或重新导出后再试。",
            "replace-audio",
            detail=detail,
        )


def run_upload_preflight(
    *,
    file_name: str = "",
    file_size: int = 0,
    audio_path: Optional[Path] = None,
    check_license: bool = True,
    check_login: bool = True,
) -> dict[str, Any]:
    """上传前的单一闸门：能自愈的登录先自愈，客户只收到一个明确动作。"""
    support_id = _new_support_id()
    try:
        if not compat.UPLOAD_CORE_READY:
            raise UploadPreflightError("UPLOAD_NOT_AVAILABLE", compat.UPLOAD_CORE_PENDING_MESSAGE,
                                       "wait-update", support_id=support_id)
        suffix = Path(file_name or (audio_path.name if audio_path else "")).suffix.lower()
        if suffix in VIDEO_EXTS:
            raise UploadPreflightError(
                "AUDIO_VIDEO_SELECTED",
                "你选择的是视频文件，请先导出为 MP3、WAV 或 M4A 音频后再上传。",
                "replace-audio",
                support_id=support_id,
            )
        if suffix not in AUDIO_EXTS:
            raise UploadPreflightError(
                "AUDIO_TYPE_UNSUPPORTED",
                "请选择 mp3、wav、m4a、aif、aiff 或 flac 音频文件。",
                "replace-audio",
                support_id=support_id,
            )
        if int(file_size or 0) <= 0 and audio_path is None:
            raise UploadPreflightError(
                "AUDIO_EMPTY",
                "这个音频没有可读取的内容，请重新选择文件。",
                "replace-audio",
                support_id=support_id,
            )
        ensure_upload_not_cooling()
        if check_license:
            try:
                _ensure_licensed()
            except Exception as exc:
                raise _license_preflight_error(exc, support_id=support_id) from exc
        if check_login:
            try:
                ensure_upload_login()
            except Exception as exc:
                raise UploadPreflightError(
                    "SUNO_LOGIN_REQUIRED",
                    "请先连接 Suno 账号，然后再开始上传。",
                    "connect-suno",
                    detail=repr(exc),
                    support_id=support_id,
                ) from exc
        ffmpeg = _check_runtime_once()
        actual_size = int(file_size or 0)
        if audio_path is not None:
            try:
                actual_size = int(audio_path.stat().st_size)
            except OSError:
                actual_size = 0
        _check_upload_disk(actual_size)
        if audio_path is not None:
            _check_audio_container_matches(audio_path)
            _check_audio_readable(audio_path, ffmpeg)
        try:
            LAST_SUPPORT_EVENT_FILE.unlink(missing_ok=True)
        except Exception:
            pass
        return {"ok": True, "message": "检查通过，正在开始上传。"}
    except UploadPreflightError as exc:
        if not exc.support_id:
            exc.support_id = support_id
        record_support_event(exc.payload()["customerError"])
        log(f"[preflight:{exc.support_id}] code={exc.error_code} action={exc.action} detail={exc.detail}")
        raise


def start_job(
    audio_path: Optional[Path],
    title: str,
    render: bool,
    split_mode: str,
    target_sec: float,
    max_sec: float,
    search_sec: float,
    remote_cut_url: str,
    remote_fallback: bool,
    source_list_path: Optional[Path] = None,
    history_id: str = "",
    upload_mode: str = "fast",
) -> Job:
    if not compat.UPLOAD_CORE_READY:
        raise UploadPreflightError("UPLOAD_NOT_AVAILABLE", compat.UPLOAD_CORE_PENDING_MESSAGE, "wait-update")
    args = [
        sys.executable,
        str(BACKEND),
    ]
    if source_list_path:
        args.extend(["--source-list", str(source_list_path)])
    elif audio_path:
        args.append(str(audio_path))
    else:
        raise RuntimeError("没有可上传的音频文件。")
    args.extend([
        "--title",
        title or (audio_path.stem if audio_path else "风聆Studio"),
        "--work-dir",
        str(RUN_DIR),
    ])
    if history_id:
        args.extend(["--history-id", history_id])
    # 普通用户只有两个显式入口：快速上传（默认）和完美上传。
    # 两种方式失败后不会悄悄切到另一种，避免客户选择与真实执行不一致。
    # 历史预切清单仍走兼容 standard，仅用于读取旧清单。
    if source_list_path:
        workflow = "standard"
    else:
        upload_mode = normalize_upload_mode(upload_mode)
        workflow = "perfect" if upload_mode == "perfect" else "fast-restore"

    def build_attempt_args(attempt_workflow: str) -> list[str]:
        attempt_args = list(args) + ["--workflow", attempt_workflow]
        if attempt_workflow == "perfect":
            # 固定为已经真歌验证过的完整听感参数，不接受环境变量修改。
            attempt_args.extend([
                "--carrier-chunk-sec", "5.1",
                "--carrier-max-sec", "5.2",
                "--carrier-guard-sec", "0.08",
                "--carrier-shard-size", "2",
            ])
        if not render:
            attempt_args.append("--no-render")
        return attempt_args

    def spawn(attempt_workflow: str) -> "subprocess.Popen[str]":
        return subprocess.Popen(
            build_attempt_args(attempt_workflow),
            cwd=str(RESOURCE_ROOT),
            # 后端旧标准流程曾自行打开结果；现在统一由 finish_job_history
            # 只打开一次，避免旧流程出现两个重复标签页。
            env={**app_env(), "SUNO_NO_BROWSER_ON_UPLOAD": "1"},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            **compat.new_session_kwargs(),
        )

    cooldown_account_key = _upload_account_key()
    proc = spawn(workflow)
    job = Job(proc, history_id=history_id, title=title, upload_mode=upload_mode, started_at=time.time())
    job.cooldown_account_key = cooldown_account_key
    # [2026-07-19 体验修复] ⑦④⑤：记录 render 开关（严格成功判定）与发起时的上传账号标识
    job.render = bool(render)
    try:
        job.account_label = str(token_status().get("accountLabel") or "")
    except Exception:
        job.account_label = ""
    job.power_guard = start_power_guard(proc.pid)
    if job.power_guard is not None:
        # [2026-07-19 分类修复] 日志提示语去掉"网络连接"字样——它会被失败分类器
        # 当成 NETWORK 证据，把文件损坏等真实原因盖掉（界面上的提示仍保留完整文案）。
        job.append("[系统] 上传期间已启用防空闲休眠，请勿合盖。\n")

    def reader() -> None:
        try:
            assert job.proc.stdout
            for line in job.proc.stdout:
                try:
                    data = json.loads(line)
                    if isinstance(data, dict) and data.get("event") == "suno-rate-limit":
                        _record_upload_cooldown(job, data)
                        continue
                    if (isinstance(data, dict) and data.get("event") == "suno-upload-retry-disabled"
                            and data.get("schema") == 1
                            and data.get("reason") in {"login_expired", "access_denied"}):
                        job.stop_auto_retry()
                        continue
                    if isinstance(data, dict):
                        job.update_summary(data)
                except Exception:
                    pass
                job.append(line)
            code = job.proc.wait()
            job.append(f"\n[退出] 退出码={code}\n")
            # 正式版只有 4X+10 秒阶梯一个上传通路；失败即保留真实原因。
            job.set_finished_code(code)
            try:
                finish_job_history(job)
                if job.final_status == "success":
                    _upload_cooldown_store().resolve_after_success(job.cooldown_account_key)
            except Exception as exc:
                # 收尾失败也必须给任务一个稳定终态，不能让历史永远停在
                # “上传中”。内部异常只进本机日志，客户看到可执行的提示。
                job.set_final_status("failed")
                job.append("[收尾] 保存任务结果没有完成，请一键自检并导出诊断报告。\n")
                log(f"[收尾] finish_job_history failed: {exc!r}")
                support_id = _new_support_id()
                customer_error = customer_error_payload(
                    "INCOMPLETE_RESULT",
                    "任务结果保存没有完成，请稍后重新检查本次上传。",
                    support_id=support_id,
                )
                job.set_summary_value("customerError", customer_error)
                record_support_event(customer_error)
                if job.history_id:
                    try:
                        update_history_item(
                            job.history_id,
                            status="failed",
                            message=customer_error["message"],
                            failureCode="INCOMPLETE_RESULT",
                            supportId=support_id,
                            reasonDetails={
                                "stage": customer_error["stage"],
                                "retryable": customer_error["retryable"],
                                "recommendedActions": customer_error["actions"],
                            },
                            finishedAt=now_text(),
                            exitCode=job.finished_code,
                            logs="\n".join(diagnostic_lines(job.text(), limit=40)),
                        )
                    except Exception as history_exc:
                        log(f"[收尾] fallback history update failed: {history_exc!r}")
        finally:
            # Popen 的 PIPE 不会因为 wait() 自动关闭；若留给 GC
            # 延后回收，会额外保留一个 fd 并触发 ResourceWarning。
            if job.proc.stdout is not None:
                try:
                    job.proc.stdout.close()
                except OSError:
                    pass
            stop_power_guard(job.power_guard)
            # 终态必须在所有历史/摘要/结果页收尾之后原子发布。清理和下一次
            # 上传读取 job.running 时，直到这里都仍会被拒绝。
            job.mark_finalized()

    threading.Thread(target=reader, daemon=True).start()
    return job


class _Part:
    """模拟 cgi.FieldStorage 单个字段的最小子集：.name/.filename/.file/.value。"""
    __slots__ = ("name", "filename", "file", "value")

    def __init__(self, name, filename, data=b"", stream=None):
        self.name = name
        self.filename = filename
        if filename is not None:
            self.file = stream if stream is not None else io.BytesIO(data)
            # 文件字段只经 .file 流式消费，不再复制一份 bytes。
            self.value = b""
        else:
            self.file = None
            self.value = data.decode("utf-8", errors="replace")

    def close(self):
        if self.file is not None:
            self.file.close()


class MultipartForm:
    """cgi.FieldStorage 在 Python 3.13 被移除后的替代，只覆盖本文件用到的接口。"""

    def __init__(self, parts):
        self._parts: dict[str, list] = {}
        for p in parts:
            self._parts.setdefault(p.name, []).append(p)

    def __contains__(self, name):
        return name in self._parts

    def __getitem__(self, name):
        items = self._parts[name]
        return items[0] if len(items) == 1 else items

    def getfirst(self, name, default=""):
        items = self._parts.get(name)
        if not items:
            return default
        v = items[0].value
        return v if isinstance(v, str) else default

    def close(self):
        for items in self._parts.values():
            for item in items:
                item.close()


def _parse_multipart(body: bytes, boundary: bytes):
    parts = []
    for seg in body.split(b"--" + boundary):
        if seg.startswith(b"\r\n"):
            seg = seg[2:]
        if not seg or seg.startswith(b"--"):   # 结束标记 --boundary--
            continue
        head_body = seg.split(b"\r\n\r\n", 1)
        if len(head_body) != 2:
            continue
        raw_headers, data = head_body
        if data.endswith(b"\r\n"):
            data = data[:-2]
        name = filename = None
        for hline in raw_headers.split(b"\r\n"):
            hl = hline.decode("utf-8", errors="replace")
            if hl.lower().startswith("content-disposition"):
                for m in re.finditer(r'(\w+)="([^"]*)"', hl):
                    if m.group(1) == "name":
                        name = m.group(2)
                    elif m.group(1) == "filename":
                        filename = m.group(2)
        if name is None:
            continue
        parts.append(_Part(name, filename, data))
    return parts


def _stream_multipart(rfile, length: int, boundary: bytes) -> list[_Part]:
    """Python 3.13 fallback：请求落临时文件，分段读入文件字段，不把音频复制到内存。"""
    if not boundary or len(boundary) > 200:
        raise RequestBodyError(400, "INVALID_MULTIPART", "上传请求格式无效，请重试。")
    if length <= 0 or length > 512 * 1024 * 1024:
        status = 413 if length > 512 * 1024 * 1024 else 400
        raise RequestBodyError(status, "UPLOAD_TOO_LARGE" if status == 413 else "INVALID_MULTIPART",
                               "上传内容过大，请减少文件后重试。" if status == 413
                               else "上传请求格式无效，请重试。")
    request_file = tempfile.TemporaryFile(prefix="fengling-multipart-")
    parts: list[_Part] = []
    try:
        remaining = length
        while remaining:
            chunk = rfile.read(min(1024 * 1024, remaining))
            if not chunk:
                raise RequestBodyError(400, "INCOMPLETE_REQUEST", "上传未传输完整，请重试。")
            request_file.write(chunk)
            remaining -= len(chunk)
        request_file.flush()
        request_file.seek(0)
        with mmap.mmap(request_file.fileno(), 0, access=mmap.ACCESS_READ) as mapped:
            delimiter = b"--" + boundary
            cursor = 0
            if mapped[:len(delimiter)] != delimiter:
                raise RequestBodyError(400, "INVALID_MULTIPART", "上传请求格式无效，请重试。")
            while True:
                cursor += len(delimiter)
                if mapped[cursor:cursor + 2] == b"--":
                    break
                if mapped[cursor:cursor + 2] != b"\r\n":
                    raise RequestBodyError(400, "INVALID_MULTIPART", "上传请求格式无效，请重试。")
                cursor += 2
                headers_end = mapped.find(b"\r\n\r\n", cursor, min(len(mapped), cursor + 65540))
                if headers_end < 0:
                    raise RequestBodyError(400, "INVALID_MULTIPART", "上传字段头无效，请重试。")
                raw_headers = mapped[cursor:headers_end]
                body_start = headers_end + 4
                next_boundary = mapped.find(b"\r\n" + delimiter, body_start)
                if next_boundary < 0:
                    raise RequestBodyError(400, "INCOMPLETE_REQUEST", "上传未传输完整，请重试。")
                name = filename = None
                for raw_line in raw_headers.split(b"\r\n"):
                    line = raw_line.decode("utf-8", errors="replace")
                    if line.lower().startswith("content-disposition"):
                        for match in re.finditer(r'(\w+)="([^"]*)"', line):
                            if match.group(1) == "name":
                                name = match.group(2)
                            elif match.group(1) == "filename":
                                filename = match.group(2)
                if name is None:
                    raise RequestBodyError(400, "INVALID_MULTIPART", "上传字段无效，请重试。")
                if filename is None:
                    if next_boundary - body_start > 65536:
                        raise RequestBodyError(413, "FIELD_TOO_LARGE", "上传参数过大，请重试。")
                    parts.append(_Part(name, None, mapped[body_start:next_boundary]))
                else:
                    part_file = tempfile.SpooledTemporaryFile(max_size=1024 * 1024, mode="w+b")
                    try:
                        offset = body_start
                        while offset < next_boundary:
                            end = min(offset + 1024 * 1024, next_boundary)
                            part_file.write(mapped[offset:end])
                            offset = end
                        part_file.seek(0)
                        parts.append(_Part(name, filename, stream=part_file))
                    except Exception:
                        part_file.close()
                        raise
                cursor = next_boundary + 2
            return parts
    except Exception:
        for part in parts:
            part.close()
        raise
    finally:
        request_file.close()


def build_form(rfile, headers):
    """按可用性选择 multipart 解析：优先 cgi（旧 Python），3.13+ 走内置 fallback。"""
    ctype = headers.get("Content-Type") or ""
    if cgi is not None:
        return cgi.FieldStorage(fp=rfile, headers=headers,
                                environ={"REQUEST_METHOD": "POST", "CONTENT_TYPE": ctype})
    try:
        length = int(headers.get("Content-Length") or "0")
    except (TypeError, ValueError) as exc:
        raise RequestBodyError(400, "INVALID_MULTIPART", "上传请求格式无效，请重试。") from exc
    m = re.search(r"boundary=([^;]+)", ctype)
    boundary = m.group(1).strip().strip('"').encode("utf-8") if m else b""
    parts = _stream_multipart(rfile, length, boundary)
    return MultipartForm(parts)


def _host_is_local(host_header: str) -> bool:
    host = str(host_header or "").split("]")[-1].rsplit(":", 1)[0].strip().strip("[]").lower()
    return host in {"127.0.0.1", "localhost", "::1", ""}


# App 内置登录窗在 suno.com 页面里把登录态 POST 到本机 /suno-token，其 Origin 是 suno.com，需放行
_SUNO_ORIGINS = {"https://suno.com", "https://www.suno.com", "https://studio.suno.com"}

# Manifest V3 登录助手通过扩展 Service Worker 访问本机桥接接口时，浏览器会把
# Origin 写成 chrome-extension://<extension-id>，而不是当前 Suno 页的 Origin。
# 手动安装扩展的 ID 会随安装路径变化，不能安全地硬编码一个 ID；因此这里只按
# Chrome/Edge 规定的 32 位扩展 ID 格式识别，并且仅对下面三个登录桥接接口放行。
# 每个接口仍有一次性配对码或 clientId/clientSecret 鉴权，其他本机接口继续拒绝。
_BROWSER_HELPER_PATHS = frozenset({
    "/api/login/helper/hello",
    "/api/login/helper/action",
    "/api/login/helper/status",
    "/suno-token",
})
_BROWSER_EXTENSION_ORIGIN_RE = re.compile(r"^chrome-extension://[a-p]{32}$")
# 2.8.1：商店模式下，别的扩展（多半是 2.5 及更早留下的手动版助手）来连登录接口时会被拒，
# 它还会先抢走页面上的连接票据，商店版就连不上。以前界面上看不到这件事。这里只记
# “最近有别的扩展来过”的时间，不记扩展 ID、不放行任何请求，只用于界面提示。
FOREIGN_HELPER_SEEN_SECONDS = 600
_foreign_helper_seen_at = 0.0


def _note_foreign_helper(origin_header: str, path: str) -> None:
    global _foreign_helper_seen_at
    origin = str(origin_header or "").strip().lower()
    if (str(path or "").split("?", 1)[0] in _BROWSER_HELPER_PATHS
            and _BROWSER_EXTENSION_ORIGIN_RE.fullmatch(origin)
            and browser_helper_install_mode() == "store"):
        _foreign_helper_seen_at = time.time()


def foreign_helper_recently_seen() -> bool:
    return _foreign_helper_seen_at > 0 and time.time() - _foreign_helper_seen_at < FOREIGN_HELPER_SEEN_SECONDS


class RequestBodyError(ValueError):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _origin_is_allowed(origin_header: str, extra: set | None = None) -> bool:
    origin = str(origin_header or "").strip()
    if origin == "":
        return True   # 无 Origin：curl/程序直连等非浏览器请求（浏览器跨域 POST 一定带 Origin）
    low = origin.lower()
    # 本机页面由 http://127.0.0.1 加载；真机 WKWebView 实测同源 POST 也会发送该 HTTP Origin。
    # 因此 file:// 与 Origin=null 都不放行，避免本地恶意页面滥用本机接口。
    if low in {f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}"}:
        return True
    if extra and low in extra:
        return True
    return False


def _request_origin_is_allowed(origin_header: str, path: str,
                               extra: set | None = None) -> bool:
    """按请求路径收窄 Origin 放行范围，避免扩展权限扩散到普通本机接口。"""
    if _origin_is_allowed(origin_header, extra):
        return True
    request_path = str(path or "").split("?", 1)[0]
    origin = str(origin_header or "").strip().lower()
    if request_path not in _BROWSER_HELPER_PATHS or not _BROWSER_EXTENSION_ORIGIN_RE.fullmatch(origin):
        return False
    expected = _browser_helper_store_extension_id()
    if browser_helper_install_mode() == "store":
        return bool(expected and hmac.compare_digest(origin, f"chrome-extension://{expected}"))
    return True


class Handler(BaseHTTPRequestHandler):
    server_version = "JinyinStudio/0.1"
    protocol_version = "HTTP/1.1"
    timeout = 30

    def log_message(self, fmt: str, *args: Any) -> None:
        if self.path.startswith("/api/stems/"):
            return  # Audio URLs contain a per-window capability, never log it.
        # 登录助手的结果长轮询是正常心跳，不逐条写诊断日志；鉴权和业务错误
        # 仍由接口自身返回，避免空轮询挤掉真正上传故障的排障窗口。FAQ 也是
        # 纯读取界面，打开它不写业务文件，也不为每次查看额外写盘。
        if self.path.split("?", 1)[0] in {
            "/api/login/helper/action",
            "/api/login/helper/status",
            "/api/support/faq",
            "/api/download/status",
            "/api/download/library/status",
        }:
            return
        log(fmt % args)

    def _guard(self, extra_origins: set | None = None) -> bool:
        if not _host_is_local(self.headers.get("Host")):
            if self.path.startswith("/api/stems/"):
                log_stem_request_error("request_guard", self.path, "REQUEST_FORBIDDEN", 403)
            self.send_json(403, {"ok": False, "message": "forbidden host"})
            return False
        if not _request_origin_is_allowed(
            self.headers.get("Origin"), self.path, extra_origins
        ):
            if self.path.startswith("/api/stems/"):
                log_stem_request_error("request_guard", self.path, "REQUEST_FORBIDDEN", 403)
            _note_foreign_helper(self.headers.get("Origin"), self.path)
            self.send_json(403, {"ok": False, "message": "forbidden origin"})
            return False
        return True

    def send_body(self, code: int, body: bytes, content_type: str) -> None:
        self.send_response(code)
        origin = self.headers.get("Origin")
        if _request_origin_is_allowed(origin, self.path, _SUNO_ORIGINS):
            self.send_header("Access-Control-Allow-Origin", origin if origin else "null")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Vary", "Origin")
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, code: int, payload: dict[str, Any]) -> None:
        self.send_body(code, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def read_json_body(self, *, max_size: int = 65536) -> dict[str, Any]:
        lengths = self.headers.get_all("Content-Length") or []
        if len(lengths) > 1 or self.headers.get("Transfer-Encoding"):
            raise RequestBodyError(400, "INVALID_REQUEST", "请求长度无效，请重试。")
        try:
            size = int(lengths[0]) if lengths else 0
        except (TypeError, ValueError) as exc:
            raise RequestBodyError(400, "INVALID_REQUEST", "请求长度无效，请重试。") from exc
        if size < 0:
            raise RequestBodyError(400, "INVALID_REQUEST", "请求长度无效，请重试。")
        if size > max_size:
            raise RequestBodyError(413, "REQUEST_TOO_LARGE", "请求内容过大，请减少内容后重试。")
        if size == 0:
            return {}
        previous_timeout = self.connection.gettimeout()
        try:
            self.connection.settimeout(30)
            raw = self.rfile.read(size)
        except (TimeoutError, socket.timeout) as exc:
            raise RequestBodyError(408, "REQUEST_TIMEOUT", "请求传输超时，请重试。") from exc
        finally:
            self.connection.settimeout(previous_timeout)
        if len(raw) != size:
            raise RequestBodyError(400, "INCOMPLETE_REQUEST", "请求未传输完整，请重试。")
        try:
            payload = json.loads(raw.decode("utf-8", errors="strict"))
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise RequestBodyError(400, "INVALID_JSON", "请求格式无效，请重试。") from exc
        if not isinstance(payload, dict):
            raise RequestBodyError(400, "INVALID_JSON", "请求格式无效，请重试。")
        return payload

    def _dispatch_request(self, callback) -> None:
        try:
            callback()
        except RequestBodyError as exc:
            self.close_connection = True
            try:
                self.send_json(exc.status, {"ok": False, "errorCode": exc.code, "message": exc.message})
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except (TimeoutError, socket.timeout):
            self.close_connection = True
            try:
                self.send_json(408, {"ok": False, "errorCode": "REQUEST_TIMEOUT",
                                     "message": "请求传输超时，请重试。"})
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
        except (ValueError, UnicodeError, json.JSONDecodeError):
            self.close_connection = True
            try:
                self.send_json(400, {"ok": False, "errorCode": "INVALID_REQUEST",
                                     "message": "请求格式无效，请重试。"})
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
        except Exception as exc:
            self.close_connection = True
            support_id = _new_support_id()
            log(f"[request:{support_id}] path={self.path.split('?', 1)[0]!r} error={type(exc).__name__}")
            try:
                self.send_json(500, {"ok": False, "errorCode": "REQUEST_FAILED",
                                     "message": "请求暂未完成，请重试。", "supportId": support_id})
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    def _resource_bytes(self, filename: str) -> bytes | None:
        try:
            return (RESOURCE_ROOT / filename).read_bytes()
        except OSError as exc:
            support_id = _new_support_id()
            log(f"[resource:{support_id}] file={filename!r} error={type(exc).__name__}")
            self.send_json(500, {
                "ok": False,
                "errorCode": "RESOURCE_MISSING",
                "message": "软件资源不完整，请重新安装当前版本。",
                "supportId": support_id,
            })
            return None

    def _download_guard(self) -> bool:
        supplied = str(self.headers.get("X-Fengling-Download-Token") or "")
        if not supplied or not supplied.isascii() or not hmac.compare_digest(supplied, DOWNLOAD_CLIENT_TOKEN):
            self.send_json(403, {"ok": False, "errorCode": "WINDOW_EXPIRED",
                                 "message": "下载窗口已更新，请重新打开软件后再试。"})
            return False
        return True

    def _suno_library_post(self, path: str) -> None:
        if not self._download_guard():
            return
        try:
            if self.headers.get_content_type() != "application/json":
                raise RequestBodyError(400, "INVALID_REQUEST", "歌曲同步请求格式无效。")
            payload = self.read_json_body(max_size=1024)
            if path.endswith("/cancel"):
                if payload:
                    raise ValueError()
            elif path.endswith("/delete"):
                if (not isinstance(payload, dict) or set(payload) != {"songId", "viewId", "confirmed"}
                        or not isinstance(payload.get("songId"), str)
                        or not suno_library.ID_RE.fullmatch(payload["songId"])
                        or not isinstance(payload.get("viewId"), str)
                        or not re.fullmatch(r"[a-f0-9]{32}", payload["viewId"])
                        or payload.get("confirmed") is not True):
                    raise ValueError()
            elif (set(payload) - {"more", "viewId"}
                  or not isinstance(payload.get("more", False), bool)
                  or not isinstance(payload.get("viewId", ""), str)
                  or (payload.get("viewId") and not re.fullmatch(r"[a-f0-9]{32}", payload["viewId"]))):
                raise ValueError()
        except RequestBodyError as error:
            self.close_connection = True
            self.send_json(error.status, {"ok": False, "errorCode": error.code, "message": error.message})
            return
        except (ValueError, TypeError):
            self.send_json(400, {"ok": False, "errorCode": "INVALID_REQUEST", "message": "歌曲同步请求无效，请重新打开下载页面。"})
            return
        with _DOWNLOAD_ACTIVITY_LOCK:
            if _app_closing:
                self.send_json(409, {"ok": False, "errorCode": "APP_CLOSING", "message": "软件正在退出，请重新打开后再同步歌曲。"})
                return
            manager = suno_library_manager()
        try:
            if path.endswith("/delete"):
                with library_delete_activity():
                    result = manager.delete_song(payload["songId"], payload["viewId"], confirmed=True,
                                                 account_lock=_login_state_lock)
                    result["library"] = manager.snapshot()
            else:
                result = (manager.cancel() if path.endswith("/cancel") else
                          manager.sync(more=payload.get("more", False), view_id=payload.get("viewId", "")))
            self.send_json(200, result)
        except suno_library.LibraryError as error:
            self.send_json(403 if error.code == "LOGIN_REQUIRED" else 409,
                           {"ok": False, "errorCode": error.code, "message": str(error)})
        except Exception:
            self.send_json(503, {"ok": False, "errorCode": "SUNO_NETWORK", "message": "歌曲同步暂时中断，请稍后重试。"})

    def _native_post(self, path: str) -> None:
        """Private native IPC: page download tokens never grant path/shutdown access."""
        global _in_app_login_operation, _in_app_login_generation
        supplied = str(self.headers.get("X-Fengling-In-App-Secret") or "")
        expected = login_security.load_or_create_secret(IN_APP_SECRET_FILE)
        if not supplied or not hmac.compare_digest(supplied, expected):
            self.send_json(403, {"ok": False, "errorCode": "NATIVE_ONLY"})
            return
        try:
            size = int(self.headers.get("Content-Length") or "0")
            if not 0 < size <= 8192 or self.headers.get_content_type() != "application/json":
                raise ValueError()
            payload = json.loads(self.rfile.read(size).decode("utf-8", "strict"))
            fields = {"directory"} if path in {"download-directory", "legacy-license-import", "legacy-history-import"} else (
                {"intent", "generation"} if path == "login-begin" else (
                    {"operationId"} if path == "login-check" else (
                        {"instanceId"} if path in {"shutdown-confirm", "shutdown-cancel", "activate-window"} else set())))
            if not isinstance(payload, dict) or set(payload) != fields:
                raise ValueError()
            if any(not isinstance(value, str) or len(value) > 4096 for value in payload.values()):
                raise ValueError()
        except (ValueError, UnicodeError, TypeError):
            self.send_json(400, {"ok": False, "errorCode": "INVALID_REQUEST"})
            return
        if path in {"legacy-license-discover", "legacy-license-auto"}:
            if not compat.IS_WINDOWS:
                self.send_json(404, {"ok": False})
                return
            import windows_legacy_license
            if path == "legacy-license-discover":
                try:
                    has_key = bool(license_client is not None and license_client.current_license_key())
                    found = not has_key and bool(windows_legacy_license.default_legacy_folders())
                except Exception:
                    found = False
                self.send_json(200, {"ok": True, "found": found})
                return
            try:
                windows_legacy_license.import_default_legacy_license()
            except LicenseError as exc:
                code = str(getattr(exc, "error_code", "") or "")
                self.send_json(409, {"ok": False, "message": str(exc),
                                     "notFound": code == "legacy_license_not_found",
                                     "offerManual": code in windows_legacy_license.MANUAL_FALLBACK_CODES,
                                     "alreadySaved": code == "legacy_license_already_saved"})
                return
            except OSError:
                self.send_json(400, {"ok": False, "message": "无法读取旧版卡密或保存校验结果，请稍后重试。"})
                return
            self.send_json(200, {"ok": True})
            return
        if path in {"legacy-license-import", "legacy-history-import"}:
            if not compat.IS_WINDOWS:
                self.send_json(404, {"ok": False})
                return
            directory = Path(payload["directory"])
            if not directory.is_absolute() or not re.fullmatch(r"[A-Za-z]:", directory.drive):
                self.send_json(400, {"ok": False, "message": "请选择这台电脑上的旧版数据文件夹。"})
                return
            if path == "legacy-license-import":
                from windows_legacy_license import import_license
                try:
                    import_license(directory)
                except LicenseError as exc:
                    self.send_json(409, {"ok": False, "message": str(exc),
                                         "alreadySaved": exc.error_code == "legacy_license_already_saved"})
                    return
                except OSError:
                    self.send_json(400, {"ok": False, "message": "无法读取旧版卡密或保存校验结果，请检查文件夹后重试。"})
                    return
                self.send_json(200, {"ok": True})
            else:
                from windows_legacy_history import import_legacy_history
                try:
                    with _history_lock:
                        imported = import_legacy_history(directory, _legacy_windows_history_path())
                except (OSError, ValueError):
                    self.send_json(400, {"ok": False, "message": "无法导入上传历史。请选择含 upload_history.json 的旧版文件夹，确认文件可读。"})
                    return
                self.send_json(200, {"ok": True, "imported": imported})
            return
        if path in {"login-begin", "login-check"}:
            with _login_state_lock:
                if _app_closing:
                    self.send_json(409, {"ok": False, "reason": "login-operation-cancelled"})
                    return
                if path == "login-check":
                    active = read_json(TOKEN_FILE, {}) or {}
                    ok = bool(_in_app_login_operation and hmac.compare_digest(
                        _in_app_login_operation, payload["operationId"])
                        and not TOKEN_CAPTURE_BLOCK_FILE.exists() and active.get("authKind") == "in-app")
                    self.send_json(200 if ok else 409, {"ok": ok, "reason": "" if ok else "login-operation-cancelled"})
                    return
                intent = payload["intent"]
                sequence = payload["generation"]
                if intent not in {"explicit", "refresh"} or not re.fullmatch(r"[0-9]{1,16}", sequence):
                    self.send_json(400, {"ok": False, "reason": "invalid-login-intent"})
                    return
                generation = int(sequence)
                if generation < _in_app_login_generation or (
                        intent == "explicit" and generation == _in_app_login_generation):
                    self.send_json(409, {"ok": False, "reason": "login-operation-cancelled"})
                    return
                if intent == "refresh":
                    active = read_json(TOKEN_FILE, {}) or {}
                    if TOKEN_CAPTURE_BLOCK_FILE.exists() or active.get("authKind") != "in-app":
                        self.send_json(409, {"ok": False, "reason": "login-operation-cancelled"})
                        return
                else:
                    _browser_bridge.cancel_pairing()
                if intent == "explicit" or not _in_app_login_operation:
                    _in_app_login_operation = uuid.uuid4().hex
                _in_app_login_generation = generation
                self.send_json(200, {"ok": True, "operationId": _in_app_login_operation})
            return
        with _DOWNLOAD_ACTIVITY_LOCK:
            if path == "activate-window":
                if payload["instanceId"] != INSTANCE_ID:
                    self.send_json(409, {"ok": False, "errorCode": "INSTANCE_CHANGED"})
                    return
                ready = False
                if not _app_closing and _native_activate_callback is not None:
                    try:
                        ready = bool(_native_activate_callback())
                    except Exception:
                        pass
                self.send_json(200 if ready else 409, {"ok": ready,
                    "errorCode": "" if ready else "NATIVE_WINDOW_STARTING"})
            elif path == "shutdown-reserve":
                reason = reserve_app_shutdown()
                self.send_json(409 if reason else 200,
                               {"ok": not reason, "errorCode": reason, "instanceId": INSTANCE_ID,
                                "leaseSeconds": int(_APP_SHUTDOWN_LEASE_SECONDS)})
            elif path == "shutdown-cancel":
                cancelled = cancel_app_shutdown_reservation(payload["instanceId"])
                self.send_json(200 if cancelled else 409, {
                    "ok": cancelled,
                    "errorCode": "" if cancelled else "INSTANCE_CHANGED",
                })
            elif path == "shutdown-confirm":
                if not commit_app_shutdown_reservation(payload["instanceId"]):
                    self.send_json(409, {"ok": False, "errorCode": "INSTANCE_CHANGED"})
                    return
                try:
                    self.send_json(202, {"ok": True})
                finally:
                    threading.Thread(target=_shutdown_after_response, args=(self.server,), daemon=True).start()
            elif path == "download-status":
                self.send_json(200, download_manager().snapshot())
            elif _app_closing or _download_starting:
                self.send_json(409, {"ok": False, "message": "后台任务正在切换，请稍后重试。"})
            else:
                result = download_manager().set_output_directory(Path(payload["directory"]))
                self.send_json(200 if result.get("ok") else 409, result)

    def _download_post(self, path: str) -> None:
        global _download_starting
        if not self._download_guard():
            return
        request_header = self.headers.get("X-Fengling-Download-Request-Id")
        request_id = str(request_header or "")
        deadline_header = self.headers.get("X-Fengling-Download-Not-After")
        not_after = 0
        if deadline_header is not None:
            if (len(self.headers.get_all("X-Fengling-Download-Not-After")) != 1
                    or request_header is None or not re.fullmatch(r"[0-9]{13}", deadline_header)
                    or int(deadline_header) > time.time() * 1000 + 90000):
                self.send_json(400, {"ok": False, "errorCode": "INVALID_REQUEST_DEADLINE",
                    "message": "下载请求有效期无效，请重新打开下载页面。"})
                return
            not_after = int(deadline_header)
        receipt = None
        owns_receipt = False
        if request_header is not None:
            if (len(self.headers.get_all("X-Fengling-Download-Request-Id")) != 1
                    or not re.fullmatch(r"[0-9a-fA-F]{32}", request_id) or path not in {
                    "/api/download/start", "/api/download/retry-failed"}):
                self.send_json(400, {"ok": False, "errorCode": "INVALID_REQUEST_ID",
                    "message": "下载请求编号无效，请重新打开下载页面。"})
                return
            request_id = request_id.lower()
            # Register before reading JSON or waiting for the activity lock.
            # Status can now distinguish this request from an unrelated idle.
            registration_error = None
            with _download_receipt_lock:
                _prune_download_receipts()
                receipt = _download_receipts.get(request_id)
                if receipt is None:
                    if sum(row["state"] == "pending" for row in _download_receipts.values()) >= _DOWNLOAD_PENDING_RECEIPT_LIMIT:
                        registration_error = (503, {"ok": False, "errorCode": "REQUEST_CAPACITY",
                            "message": "仍有下载请求等待核对，请稍后再试。"})
                    else:
                        receipt = {"state": "pending", "path": path, "bodyHash": ""}
                        _download_receipts[request_id] = receipt
                        owns_receipt = True
                elif receipt["path"] != path:
                    registration_error = (409, {"ok": False, "errorCode": "REQUEST_ID_CONFLICT",
                        "message": "下载请求编号已用于另一项操作，请勿重复提交。"})
            if registration_error is not None:
                self.send_json(*registration_error)
                return

        def reply(code: int, result: dict[str, Any]) -> None:
            if owns_receipt:
                encoded = json.dumps(result, ensure_ascii=False)
                # Snapshots contain at most five jobs. Bound the exceptional
                # case too, retaining enough receipt data to reconcile safely.
                if len(encoded.encode("utf-8")) > 131072:
                    encoded = json.dumps({key: result[key] for key in (
                        "ok", "status", "running", "batchId", "jobId", "errorCode") if key in result})
                with _download_receipt_lock:
                    if receipt["state"] != "done":
                        receipt.update(state="done", statusCode=code, resultJson=encoded,
                                       finishedAt=time.monotonic())
                        _prune_download_receipts()
            # A closed socket cannot undo the receipt or start a second job.
            try:
                self.send_json(code, result)
            except (BrokenPipeError, ConnectionResetError, OSError):
                self.close_connection = True

        try:
            size = int(self.headers.get("Content-Length") or "0")
            if not 0 < size <= 16384 or self.headers.get_content_type() != "application/json":
                raise ValueError("invalid request")
            previous_timeout = self.connection.gettimeout()
            try:
                self.connection.settimeout(30)
                raw = self.rfile.read(size)
            finally:
                self.connection.settimeout(previous_timeout)
            if len(raw) != size:
                raise ValueError("incomplete request")
            if receipt is not None:
                digest = hashlib.sha256(raw).hexdigest()
                duplicate_result = None
                with _download_receipt_lock:
                    if owns_receipt:
                        receipt["bodyHash"] = digest
                    elif ((receipt["bodyHash"] and receipt["bodyHash"] != digest)
                          or (receipt["state"] == "done" and not receipt["bodyHash"])):
                        duplicate_result = (409, {"ok": False, "errorCode": "REQUEST_ID_CONFLICT",
                            "message": "下载请求编号与原请求内容不一致，已停止重复提交。"})
                    elif receipt["state"] == "done":
                        duplicate_result = (receipt["statusCode"], json.loads(receipt["resultJson"]))
                    else:
                        duplicate_result = (409, {"ok": False, "errorCode": "REQUEST_PENDING",
                            "message": "这次下载请求仍在处理中，请继续核对状态，不要重复提交。"})
                if duplicate_result is not None:
                    reply(*duplicate_result)
                    return
            payload = json.loads(raw.decode("utf-8", "strict"))
            if not isinstance(payload, dict):
                raise ValueError("invalid request")
            allowed = {"url", "urls", "format", "libraryViewId"} if path == "/api/download/start" else (
                {"jobId"} if path in {"/api/download/cancel", "/api/download/support"} else set())
            if set(payload) - allowed:
                raise ValueError("invalid request")
            strings = {key: value for key, value in payload.items() if key != "urls"}
            if any(not isinstance(value, str) or len(value) > 2048 for value in strings.values()):
                raise ValueError("invalid request")
            if path == "/api/download/start":
                if "libraryViewId" in payload and ("urls" not in payload or
                        not re.fullmatch(r"[a-f0-9]{32}", payload["libraryViewId"])):
                    raise ValueError("invalid library selection")
                if ("url" in payload) == ("urls" in payload):
                    raise ValueError("provide exactly one source form")
                if "urls" in payload and (not isinstance(payload["urls"], list) or
                        not 1 <= len(payload["urls"]) <= suno_download_jobs.MAX_BATCH_SIZE or
                        any(not isinstance(url, str) or not url.strip() or len(url) > 2048
                            for url in payload["urls"])):
                    raise ValueError("invalid source list")
            if path == "/api/download/cancel" and not payload.get("jobId"):
                raise ValueError("missing job")
        except (ValueError, UnicodeError, TypeError, OSError):
            reply(400, {"ok": False, "errorCode": "INVALID_REQUEST",
                                 "message": "下载请求无效，请检查链接和格式。"})
            return
        try:
            manager = download_manager()
            if path in {"/api/download/start", "/api/download/retry-failed"}:
                with _DOWNLOAD_ACTIVITY_LOCK:
                    if _app_closing:
                        reply(409, {"ok": False, "errorCode": "APP_CLOSING",
                                             "message": "软件正在退出，请重新打开后再下载。"})
                        return
                    with _UPDATE_LOCK:
                        updating = bool(_UPDATE_STATE.get("installing")) or bool(
                            _AUTO_UPDATE_THREAD is not None and _AUTO_UPDATE_THREAD.is_alive())
                    if updating:
                        reply(409, {"ok": False, "errorCode": "UPDATE_BUSY",
                                             "message": "软件正在更新，请完成更新后再下载。"})
                        return
                    if download_job_running():
                        reply(409, {"ok": False, "errorCode": "BUSY",
                                             "message": "当前下载尚未结束，请完成或取消后再开始新一批。"})
                        return
                    if _library_delete_running:
                        reply(409, {"ok": False, "errorCode": "BUSY", "message": "正在核对歌曲删除结果，请稍后再下载。"})
                        return
                    _download_starting = True
                try:
                    _ensure_licensed()
                    with _DOWNLOAD_ACTIVITY_LOCK:
                        if _app_closing:
                            reply(409, {"ok": False, "errorCode": "APP_CLOSING",
                                                 "message": "软件正在退出，请重新打开后再下载。"})
                            return
                        if not_after and time.time() * 1000 >= not_after:
                            reply(409, {"ok": False, "errorCode": "REQUEST_EXPIRED",
                                "message": "本次下载未在有效期内开始，已停止迟到请求；请核对已有结果后再下载。"})
                            return
                        if path == "/api/download/retry-failed":
                            result = manager.retry_failed()
                        elif "libraryViewId" in payload:
                            # Login writes and this selection-to-start boundary
                            # share a lock. The library itself never acquires it
                            # in reverse order while fetching a network page.
                            with _login_state_lock:
                                urls = suno_library_manager().validate_selection(payload["urls"], payload["libraryViewId"])
                                result = manager.start_batch(urls, payload.get("format", "mp3"))
                        elif "urls" in payload:
                            result = manager.start_batch(payload["urls"], payload.get("format", "mp3"))
                        else:
                            result = manager.start(payload.get("url", ""), payload.get("format", "mp3"))
                except LicenseError as license_exc:
                    # Keep the start reservation until the failed attempt and
                    # its independent support event are visible to all windows.
                    start_code, start_status = _license_start_failure(license_exc)
                    _record_license_error(license_exc, _license_customer_error(license_exc))
                    with _DOWNLOAD_ACTIVITY_LOCK:
                        result = manager.record_start_failure(start_code, http_status=start_status)
                    reply(start_status, result)
                    return
                except suno_library.LibraryError as error:
                    reply(403 if error.code == "LOGIN_REQUIRED" else 409,
                          {"ok": False, "errorCode": error.code, "message": str(error)})
                    return
                except Exception:
                    with _DOWNLOAD_ACTIVITY_LOCK:
                        result = manager.record_start_failure("DOWNLOAD_UNAVAILABLE", http_status=500)
                    reply(500, result)
                    return
                finally:
                    with _DOWNLOAD_ACTIVITY_LOCK:
                        _download_starting = False
            elif path in {"/api/download/cancel", "/api/download/cancel-all"}:
                with _DOWNLOAD_ACTIVITY_LOCK:
                    if _download_starting:
                        reply(409, {"ok": False, "errorCode": "BUSY",
                                             "message": "正在启动下载，请稍后再取消。"})
                        return
                    result = (manager.cancel_all() if path.endswith("/cancel-all") else
                              manager.cancel(payload.get("jobId", "")))
            elif path == "/api/download/support":
                result = download_support_payload(payload.get("jobId", ""))
            else:
                state = manager.snapshot()
                saved = [row for row in (state.get("jobs") or [state])
                         if row.get("status") == "succeeded" and row.get("savedPath")]
                destination = next((Path(row["savedPath"]) for row in reversed(saved)
                                    if Path(row["savedPath"]).is_file()), None)
                # The directory is server-owned: never accept a path from this POST.
                directory = destination.parent if destination is not None else (
                    Path(state["outputDirectory"]) if state.get("outputDirectory")
                    and not state.get("directoryError") else None)
                if directory is None or not directory.is_absolute() or not directory.is_dir():
                    reply(404, {"ok": False, "errorCode": "DIRECTORY_UNAVAILABLE",
                                         "message": "保存文件夹暂不可用，请连接原磁盘或重新选择文件夹；已保存歌曲不会删除。"})
                    return
                open_path(directory)
                result = {"ok": True}
            reply(200 if result.get("ok", True) else 409, result)
        except Exception:
            reply(500, {"ok": False, "errorCode": "DOWNLOAD_UNAVAILABLE",
                                 "message": "下载没有启动，请稍后重试。"})

    def do_OPTIONS(self) -> None:
        if not _request_origin_is_allowed(
            self.headers.get("Origin"), self.path, _SUNO_ORIGINS
        ):
            self.send_json(403, {"ok": False})
            return
        self.send_json(204, {})

    def do_GET(self) -> None:
        self._dispatch_request(self._do_GET)

    def _do_GET(self) -> None:
        if not self._guard():
            return
        if self.path == "/" or self.path.startswith("/?"):
            panel = self._resource_bytes("stem_panel.html")
            if panel is None:
                return
            page = HTML.replace("__FENGLING_STEM_PANEL__", panel.decode("utf-8"))
            # Normal client startup injects the lazy, account-scoped runtime.
            # Bare fixture servers can still explicitly hide this module.
            if getattr(self.server, "stem_workspace", None) is None and getattr(self.server, "stem_jobs", None) is None:
                page = page.replace('<button class="tab-btn" type="button" data-tab="tabStems">分轨与伴奏</button>', '')
            page = ui_identity.decorate_html(page).replace("__FENGLING_DOWNLOAD_TOKEN__", DOWNLOAD_CLIENT_TOKEN)
            # 批量上限与服务端同源下发，前端不再另写一份 10。
            page = page.replace("__FENGLING_DOWNLOAD_MAX_BATCH__", str(suno_download_jobs.MAX_BATCH_SIZE))
            page = page.replace("__FENGLING_STEM_TOKEN__", STEM_CLIENT_TOKEN)
            if compat.IS_WINDOWS:
                theme = self._resource_bytes(WINDOWS_THEME_FILE)
                if theme is None:
                    return
                page = windows_theme_page(page, theme.decode("utf-8"))
            self.send_body(200, page.encode("utf-8"), "text/html; charset=utf-8")
            return
        if self.path in {"/assets/stem-ui.js", "/assets/stem-ui.css"}:
            filename, mime = ("stem_ui.js", "text/javascript") if self.path.endswith(".js") else ("stem_ui.css", "text/css")
            body = self._resource_bytes(filename)
            if body is not None:
                self.send_body(200, body, mime + "; charset=utf-8")
            return
        if self.path.startswith("/api/stems/"):
            parsed = urllib.parse.urlsplit(self.path)
            query = urllib.parse.parse_qs(parsed.query)
            supplied = str(self.headers.get("X-Fengling-Stem-Token") or "")
            if not supplied and len(query.get("token", [])) == 1:
                supplied = query["token"][0]
            if not supplied or not supplied.isascii() or not hmac.compare_digest(supplied, STEM_CLIENT_TOKEN):
                log_stem_request_error("request_guard", self.path, "REQUEST_TOKEN", 403)
                self.send_json(403, {"ok": False, "message": "伴奏窗口已更新，请重新打开试用页。"})
                return
            workspace = getattr(self.server, "stem_workspace", None)
            jobs = getattr(self.server, "stem_jobs", None)
            if jobs is not None:
                state = jobs.snapshot()
                workspace = jobs.workspace if state["state"] == "ready" else None
            if parsed.path == "/api/stems/status":
                payload = state if jobs is not None else workspace.snapshot() if workspace else {"ok": True, "state": "empty", "canSubmit": False,
                    "message": "还没有载入已完成的分离结果。此功能仍在本地试用阶段，新歌曲自动提交尚未开放。"}
                payload = dict(payload)
                payload = _stem_web_status(self.server, payload)
                if getattr(self.server, "_stem_operations", 0):
                    payload.update(canNew=False, canSelect=False, exportBusy=True)
                self.send_json(200, payload)
                return
            if parsed.path == "/api/stems/export/status":
                from stem_jobs import JobError
                try:
                    if set(query) - {"token", "id"} or len(query.get("id", [])) > 1:
                        raise JobError("INVALID_EXPORT", "导出查询无效，请重新检测。")
                    self.send_json(200, stem_exports(self.server).snapshot(query.get("id", [None])[0]))
                except JobError as error:
                    log_stem_request_error("request_action", self.path, error.code, 409)
                    self.send_json(409, {"ok": False, "errorCode": error.code, "message": str(error)})
                return
            match = re.fullmatch(r"/api/stems/(audio|download)/(remove|extract|pair|track-\d{2}|all|selection-[a-f0-9]{16})-(mp3|wav)", parsed.path)
            selection = re.fullmatch(r"/api/stems/download/selection-(mp3|wav)", parsed.path)
            if selection and workspace and callable(getattr(workspace, "serve_selection", None)) and set(query) <= {"token", "tracks"}:
                from stem_separation import StemError
                try:
                    if len(query.get("tracks", [])) != 1:
                        raise ValueError()
                    with stem_activity(self.server):
                        if current_stem_workspace(self.server) is not workspace:
                            raise ValueError()
                        workspace.serve_selection(self, query.get("tracks", [""])[0], selection[1])
                except ValueError:
                    log_stem_request_error("request_parse", self.path, "REQUEST_INVALID", 400)
                    self.send_json(400, {"ok": False, "message": "请选择本次分离中的有效音轨。"})
                except _stem_client_gone_errors():
                    self.close_connection = True
                except StemError as error:
                    log_stem_request_error("request_action", self.path, error.code, 409)
                    self.send_json(409, {"ok": False, "errorCode": error.code, "message": str(error) + " 已有结果保留，不要重新分离。"})
                except OSError:
                    log_stem_request_error("request_action", self.path, "SAVE_FAILED", 409)
                    self.send_json(409, {"ok": False, "errorCode": "SAVE_FAILED", "message": "音轨打包未完成，请检查磁盘空间和权限。已分离的结果仍保留，不要重新分离。"})
                except Exception:
                    log_stem_request_error("request_action", self.path, "REQUEST_FAILED", 409)
                    self.send_json(409, {"ok": False, "message": "音轨暂不可用，请重新检测当前任务，已有结果保留。"})
                return
            if not match or set(query) - {"token"}:
                log_stem_request_error("request_parse", self.path, "REQUEST_NOT_FOUND", 404)
                self.send_json(404, {"ok": False})
            elif workspace is None:
                log_stem_request_error("request_action", self.path, "NOT_READY", 409)
                self.send_json(409, {"ok": False, "message": "没有可下载的分离结果。"})
            else:
                from stem_separation import StemError
                try:
                    release = reserve_stem_activity(self.server)
                    try:
                        if current_stem_workspace(self.server) is not workspace:
                            raise ValueError()
                        # Windows: WebView2 stops reading a preview once it has buffered
                        # enough and keeps the request open until playback ends. The
                        # verified file is already open, so release the activity count
                        # after the headers: export, switching and exit are not BUSY
                        # while a preview streams. _ensure (and accompaniment mixing)
                        # still runs inside the reservation.
                        streaming = {"before_body": release} if compat.IS_WINDOWS and match[1] == "audio" else {}
                        workspace.serve(self, match[2] + "-" + match[3], attachment=match[1] == "download", **streaming)
                    finally:
                        release()
                except _stem_client_gone_errors():
                    self.close_connection = True
                except StemError as error:
                    log_stem_request_error("request_action", self.path, error.code, 409)
                    self.send_json(409, {"ok": False, "errorCode": error.code, "message": str(error) + " 已有结果保留，不要重新分离。"})
                except ValueError:
                    log_stem_request_error("request_action", self.path, "EXPORT_EXPIRED", 410)
                    self.send_json(410, {"ok": False, "errorCode": "EXPORT_EXPIRED", "message": "歌曲已变化或临时下载链接已过期，请返回对应记录重新准备下载。不会重新分离。"})
                except OSError:
                    log_stem_request_error("request_action", self.path, "SAVE_FAILED", 409)
                    self.send_json(409, {"ok": False, "errorCode": "SAVE_FAILED", "message": "音轨导出未完成，请检查磁盘空间和权限。已有结果保留，不会重新分离。"})
                except Exception:
                    log_stem_request_error("request_action", self.path, "REQUEST_FAILED", 409)
                    self.send_json(409, {"ok": False, "message": "音轨暂不可用，请重新检测当前任务，已有结果保留。"})
            return
        if self.path == "/assets/suno-download.js":
            body = self._resource_bytes("suno_download_ui.js")
            if body is not None:
                self.send_body(200, body, "text/javascript; charset=utf-8")
            return
        if self.path == "/assets/upload-sound.js":
            body = self._resource_bytes("upload_sound_ui.js")
            if body is not None:
                self.send_body(200, body, "text/javascript; charset=utf-8")
            return
        if self.path == "/api/download/library/status":
            if self._download_guard():
                self.send_json(200, suno_library_snapshot())
            return
        if self.path.split("?", 1)[0] == "/api/download/status":
            if self._download_guard():
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query, keep_blank_values=True)
                request_id = ""
                not_after = 0
                if query:
                    values = query.get("requestId", [])
                    deadlines = query.get("notAfter", [])
                    if (set(query) - {"requestId", "notAfter"} or len(values) != 1
                            # 这条只读对账查询刻意不设有效期上界，也不设下界：notAfter
                            # 只用来判 expired/unknown 回执，越界或已过期都没有安全后果，
                            # 而拒答会掐断“回执未确认”时唯一的自愈通道 —— 墙钟向后跳
                            # 超过 30 秒时，页面自己签发的 now+60000 就会落在 now+90000
                            # 之外，整块下载面板会在该标签页会话里永久锁死。上界只属于
                            # POST（会写入、会起任务）那一侧，见 _download_post。
                            or ("notAfter" in query and (len(deadlines) != 1
                                or not re.fullmatch(r"[0-9]{13}", deadlines[0])))
                            or not re.fullmatch(r"[0-9a-fA-F]{32}", values[0])):
                        self.send_json(400, {"ok": False, "errorCode": "INVALID_REQUEST_ID",
                            "message": "下载请求编号无效，请重新打开下载页面。"})
                        return
                    request_id = values[0].lower()
                    not_after = int(deadlines[0]) if deadlines else 0
                with _DOWNLOAD_ACTIVITY_LOCK:
                    state = {"ok": True, **download_manager().snapshot(),
                             "operationPending": _download_starting, "library": suno_library_snapshot()}
                if request_id:
                    state["requestReceipt"] = _download_request_receipt(request_id, not_after)
                self.send_json(200, state)
            return
        if self.path == "/api/download/support":
            if self._download_guard():
                self.send_json(200, download_support_payload())
            return
        if self.path.startswith("/api/runtime/identity"):
            self.send_json(200, runtime_identity_payload())
            return
        if self.path.startswith("/api/status"):
            payload = status_payload()
            with job_lock:
                job = current_job
                if job:
                    # [2026-07-19 体验修复] ⑦：finalStatus 是后端写史后的最终裁决，
                    # 前端只在它等于 success 时才显示 100%
                    payload["job"] = job.status_snapshot()
            self.send_json(200, payload)
            return
        if self.path.startswith("/api/license/status"):
            try:
                force = "force=1" in urllib.parse.urlsplit(self.path).query.split("&")
                self.send_json(200, {"ok": True, **_license_status_payload(force=force)})
            except Exception as exc:
                self.send_json(200, {"ok": True, "activated": False, "machineId": "", "machineLabel": "", "message": str(exc)})
            return
        if self.path.startswith("/api/update/status"):
            self.send_json(200, {"ok": True, **update_status_payload()})
            return
        if self.path.split("?", 1)[0] == "/api/support/faq":
            self.send_json(200, support_faq_payload())
            return
        if self.path.startswith("/api/history"):
            self.send_json(200, {"ok": True, "items": customer_history_items()})
            return
        if self.path.startswith("/api/job"):
            with job_lock:
                job = current_job
            if not job:
                self.send_json(200, {"ok": True, "running": False, "logs": ""})
                return
            self.send_json(200, {"ok": True, **job.status_snapshot()})
            return
        if self.path.startswith("/api/local-temp-info"):
            # [2026-07-19 体验修复] ⑨：只读统计本地临时文件总量，供界面显示可释放空间
            try:
                self.send_json(200, {"ok": True, **local_temp_info()})
            except Exception as exc:
                self.send_json(400, {"ok": False, "message": str(exc)})
            return
        self.send_json(404, {"ok": False, "message": "接口不存在。"})

    def do_POST(self) -> None:
        self._dispatch_request(self._do_POST)

    def _do_POST(self) -> None:
        global current_job, _job_starting
        if self.path.startswith("/api/stems/"):
            if not self._guard():
                return
            supplied = str(self.headers.get("X-Fengling-Stem-Token") or "")
            if not supplied or not supplied.isascii() or not hmac.compare_digest(supplied, STEM_CLIENT_TOKEN):
                log_stem_request_error("request_guard", self.path, "REQUEST_TOKEN", 403)
                self.send_json(403, {"ok": False, "message": "伴奏窗口已更新，请重新打开试用页。"})
                return
            jobs = getattr(self.server, "stem_jobs", None)
            if jobs is None and self.path != "/api/stems/export":
                log_stem_request_error("request_guard", self.path, "READ_ONLY", 409)
                self.send_json(409, {"ok": False, "message": "此窗口只支持已有分离结果，不会提交新任务。"})
                return
            from stem_jobs import JobError
            from stem_separation import StemError
            if self.path == "/api/stems/local-file":
                # Local-file separation was removed from the product. Reject
                # before reading any request body so stale pages cannot upload
                # a user's audio after an upgrade. Existing task journals and
                # completed results remain readable through their normal routes.
                log_stem_request_error("request_guard", self.path, "LOCAL_SOURCE_REMOVED", 410)
                self.close_connection = True
                self.send_json(410, {"ok": False, "errorCode": "LOCAL_SOURCE_REMOVED",
                                     "message": "本地歌曲分轨已取消。请使用 Suno 已生成歌曲的链接；旧分轨记录和已下载文件不会删除。"})
                return
            request_stage = "request_parse"
            try:
                size = int(self.headers.get("Content-Length") or "0")
                if not 0 < size <= 4096 or self.headers.get("Transfer-Encoding"):
                    raise ValueError()
                payload = json.loads(self.rfile.read(size).decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError()
                request_stage = "request_action"
                if self.path == "/api/stems/sound-claim":
                    # 只读当前状态并记一笔“已响过”，不进分轨互斥区、不碰任务账本；
                    # 任何意外都当作不响，绝不影响分轨本身。
                    claims = getattr(self.server, "stem_sound_claims", None)
                    granted = False
                    try:
                        granted = bool(claims.claim(jobs.snapshot(), payload.get("taskId"), payload.get("requestId"))) if claims else False
                    except Exception:
                        granted = False
                    self.send_json(200, {"ok": True, "granted": granted})
                    return
                if self.path == "/api/stems/export":
                    result = stem_exports(self.server).start(payload.get("kind"), payload.get("format"))
                else:
                    with stem_activity(self.server, exclusive=True):
                        if self.path in {"/api/stems/start", "/api/stems/resume", "/api/stems/web/prepare", "/api/stems/web/import"} and getattr(self.server, "stem_require_license", False):
                            _ensure_licensed()
                        if self.path.startswith("/api/stems/web/"):
                            result = _stem_web_post(self.server, jobs, self.path, payload)
                        elif self.path == "/api/stems/start":
                            options = {"confirmed": payload.get("confirmed") is True}
                            if "mode" in payload:
                                options["mode"] = payload["mode"]
                            result = jobs.start(payload.get("url", ""), **options)
                        elif self.path == "/api/stems/refresh":
                            result = jobs.refresh_async()
                        elif self.path == "/api/stems/resume" and callable(getattr(jobs, "resume", None)):
                            result = jobs.resume(confirmed=payload.get("confirmed") is True)
                        elif self.path == "/api/stems/pause":
                            result = jobs.pause()
                        elif self.path == "/api/stems/new" and callable(getattr(jobs, "new_task", None)):
                            result = jobs.new_task()
                            stem_exports(self.server).clear()
                        elif self.path == "/api/stems/defer" and callable(getattr(jobs, "defer_current", None)):
                            result = jobs.defer_current(confirmed=payload.get("confirmed") is True)
                            stem_exports(self.server).clear()
                        elif self.path == "/api/stems/select" and callable(getattr(jobs, "select_task", None)):
                            result = jobs.select_task(payload.get("taskId"))
                            stem_exports(self.server).clear()
                        else:
                            log_stem_request_error("request_parse", self.path, "REQUEST_NOT_FOUND", 404)
                            self.send_json(404, {"ok": False})
                            return
                self.send_json(200, result)
            except (BrokenPipeError, ConnectionResetError):
                # A long result download may outlive the page's fetch timeout.
                # Do not turn an accepted task into an error or send twice.
                self.close_connection = True
            except (JobError, StemError) as error:
                log_stem_request_error(request_stage, self.path, error.code, 409)
                self.send_json(409, {"ok": False, "errorCode": error.code, "message": str(error)})
            except LicenseError as license_exc:
                _record_license_error(license_exc, _license_customer_error(license_exc))
                start_code, start_status = _license_start_failure(license_exc)
                log_stem_request_error("request_guard", self.path, start_code, start_status)
                self.send_json(start_status, {"ok": False, "errorCode": start_code,
                                              "message": _STEM_LICENSE_MESSAGES[start_code]})
            except Exception:
                log_stem_request_error(request_stage, self.path, "REQUEST_INVALID" if request_stage == "request_parse" else "REQUEST_FAILED", 400)
                self.send_json(400, {"ok": False, "message": "分离请求未确认完成，请查询原任务；不会自动重新提交。"})
            return
        if self.path.split("?", 1)[0] == "/api/login/helper/hello":
            # 助手只报到版本，不读取/回传 Suno token，也不消耗一次性配对码。
            # 软件因此能快速区分“没装 / 版本旧 / 已连接”。
            if not self._guard(_SUNO_ORIGINS):
                return
            try:
                size = int(self.headers.get("Content-Length") or "0")
                if size <= 0 or size > 16_384:
                    raise ValueError("invalid request size")
                incoming = json.loads(self.rfile.read(size).decode("utf-8", errors="strict"))
                if not isinstance(incoming, dict):
                    raise ValueError("invalid request")
                version = str(incoming.get("extensionVersion") or "").strip()
                observed, reason = _browser_bridge.observe(
                    str(incoming.get("clientId") or "").lower(),
                    str(incoming.get("clientSecret") or ""),
                    str(incoming.get("pairTicket") or ""),
                )
                if not observed:
                    self.send_json(403, {
                        "ok": False,
                        "reason": reason,
                        "message": "登录助手尚未与本机软件建立安全连接。",
                    })
                    return
                instance_id = incoming.get("extensionInstanceId")
                install_report_allowed = _browser_helper_install_report_allowed(instance_id)
                # 先记录“检测到了哪个安装来源”，再判断版本。这样 0.7.2
                # 旧手动助手会被明确识别为待迁移，而不是伪装成“完全没装”。
                _record_browser_helper(
                    version,
                    current_pairing=(
                        reason in {"pairing-ready", "paired-current"}
                        and _version_at_least(version, BROWSER_HELPER_MIN_VERSION)
                        and install_report_allowed
                    ),
                    instance_id=instance_id,
                    browser_family=incoming.get("browserFamily"),
                    pairing_expires_at=_browser_bridge.pending_pairing_deadline(),
                )
                if not _version_at_least(version, BROWSER_HELPER_MIN_VERSION):
                    self.send_json(426, {
                        "ok": False,
                        "reason": "extension-too-old",
                        "message": "登录助手版本过旧，请先更新。",
                        "minimumVersion": BROWSER_HELPER_MIN_VERSION,
                    })
                    return
                if not install_report_allowed:
                    self.send_json(409, {
                        "ok": False,
                        "reason": "helper-migration-required",
                        "message": "检测到手动安装版登录助手，请卸载后改用商店版。",
                    })
                    return
                _browser_bridge.record_helper_version(
                    str(incoming.get("clientId") or "").lower(),
                    str(incoming.get("clientSecret") or ""), version,
                )
                self.send_json(200, {
                    "ok": True,
                    # Additive metadata. Unmodified 0.7.3/0.7.4 ignore it and
                    # continue using their original paths and request fields.
                    "bridgeProtocol": {
                        "version": login_security.BRIDGE_PROTOCOL_VERSION,
                        "capabilities": sorted(login_security.helper_capabilities(version)),
                    },
                    "browserHelper": browser_helper_status(
                        browser_family=incoming.get("browserFamily")
                    ),
                })
            except Exception as exc:
                self.send_json(400, {"ok": False, "reason": "invalid-helper-hello", "message": str(exc)})
            return

        if self.path.split("?", 1)[0] in {"/api/login/helper/action", "/api/login/helper/status"}:
            # 结果页只交给当前已配对且账号匹配的浏览器 Profile。请求不携带
            # Suno token，返回也只可能是风聆自己生成的 /song/ 链接。
            if not self._guard(_SUNO_ORIGINS):
                return
            try:
                size = int(self.headers.get("Content-Length") or "0")
                if size <= 0 or size > 16_384:
                    raise ValueError("invalid request size")
                incoming = json.loads(self.rfile.read(size).decode("utf-8", errors="strict"))
                if not isinstance(incoming, dict):
                    raise ValueError("invalid request")
                client_id = str(incoming.get("clientId") or "").lower()
                client_secret = str(incoming.get("clientSecret") or "")
                bridge_ok, reason, _paired_now = _browser_bridge.authenticate(
                    client_id, client_secret, ""
                )
                if not bridge_ok:
                    self.send_json(403, {"ok": False, "reason": reason})
                    return
                # extensionInstanceId 是公开且由客户端自报的迁移信息，不是安全凭证。
                # 自报手动版时给出明确迁移提示；0.7.3 action 没有该字段时，继续依靠
                # 一次性建立的随机配对密钥、账号绑定与 browserClientKey 校验。
                reported_instance = str(incoming.get("extensionInstanceId") or "").strip()
                if reported_instance and not _browser_helper_install_report_allowed(
                    reported_instance
                ):
                    self.send_json(409, {
                        "ok": False,
                        "reason": "helper-migration-required",
                        "message": "检测到手动安装版登录助手，请卸载后改用商店版。",
                    })
                    return
                token_data = read_json(TOKEN_FILE, {}) or {}
                account_subject = str(token_data.get("accountSubject") or "")
                if (
                    str(token_data.get("authKind") or "") != "paired-browser"
                    or not account_subject
                    or not _browser_bridge.account_matches(client_id, account_subject)
                    or not hmac.compare_digest(
                        _browser_client_key(client_id),
                        str(token_data.get("browserClientKey") or ""),
                    )
                ):
                    self.send_json(409, {"ok": False, "reason": "not-current-browser"})
                    return
                if self.path.split("?", 1)[0] == "/api/login/helper/status":
                    fresh = bool(not TOKEN_CAPTURE_BLOCK_FILE.exists()
                                 and _valid_login_token(str(token_data.get("token") or ""))[0])
                    self.send_json(200, {"ok": True, "connected": fresh,
                                        "reason": "connected" if fresh else "login-expired"})
                    return
                stem_bridge = getattr(self.server, "stem_web_handoff", None)
                helper_caps = incoming.get("helperCapabilities")
                target = _browser_client_key(client_id)
                # [#46] 这是整个协议里唯一带 helperCapabilities 的入口，能力三态只在
                # 这里取数；版本号则取自配对文件（body 不带版本号）。
                # helper_version_for_key 对“没记过版本”和“版本太旧”都返回空串，
                # 所以空串只能当未知，不能当成不兼容。
                # 这次取版本在 stem_bridge 为 None 的形态下是新增的一次状态文件读取
                # （同一请求此前已读过两次：authenticate 与 account_matches）。
                helper_version = _browser_bridge.helper_version_for_key(target)
                record_browser_helper_capabilities(helper_version, helper_caps,
                    target=target, account=account_subject,
                    browser_family=_normalize_browser_family(token_data.get("browserFamily")))
                if stem_bridge is not None:
                    version_supported = "stem-web-handoff-v1" in login_security.helper_capabilities(helper_version)
                    stem_bridge.observe(target, account_subject, version_supported, helper_caps)
                if "stemEvent" in incoming:
                    accepted = (stem_bridge.accept_event(target, account_subject,
                                  incoming["stemEvent"],
                                  lambda task, kind: self.server.stem_jobs.web_submission_event(task, kind),
                                  capabilities=helper_caps)
                               if stem_bridge is not None and
                                  stem_bridge.available(target, account_subject) else False)
                    self.send_json(200 if accepted else 409, {"ok": accepted})
                    return
                ack_id = str(incoming.get("ackCommandId") or "").strip()
                if ack_id:
                    self.send_json(200, {
                        "ok": _ack_browser_result_command(client_id, ack_id, stem_bridge=stem_bridge),
                        "acknowledged": True,
                    })
                    return
                wait_seconds = max(0.0, min(
                    float(incoming.get("waitSeconds") or 0.0),
                    _RESULT_LONG_POLL_MAX_SECONDS,
                ))
                action = _next_browser_result_command(
                    client_id, wait_seconds=wait_seconds, stem_bridge=stem_bridge,
                    stem_account=account_subject, helper_capabilities=helper_caps,
                )
                self.send_json(200, {"ok": True, "action": action or None})
            except Exception as exc:
                self.send_json(400, {"ok": False, "reason": "invalid-helper-action", "message": str(exc)})
            return

        if self.path.startswith("/suno-token"):
            # 扩展/内置登录窗从 suno.com 页面发登录态。Origin 只能证明网页来源，
            # 不能证明浏览器 Profile 或 macOS 用户；1.3 起必须再通过配对密钥。
            if not self._guard(_SUNO_ORIGINS):
                return
            try:
                size = int(self.headers.get("Content-Length") or "0")
                if size <= 0 or size > 65_536:
                    raise ValueError("invalid request size")
                incoming = json.loads(self.rfile.read(size).decode("utf-8", errors="strict"))
                if not isinstance(incoming, dict):
                    raise ValueError("invalid request")
                # Serialize capture with disconnect and other in-flight tabs.
                # Request-body I/O above is deliberately outside this lock.
                with _login_state_lock:
                    if _app_closing:
                        self.send_json(409, {"ok": False, "reason": "login-operation-cancelled"})
                        return
                    token = str(incoming.get("token") or "")
                    token_ok, token_error = _valid_login_token(token)
                    if not token_ok:
                        raise ValueError(token_error)
                    incoming_sub = _jwt_subject(token)

                    supplied_internal = str(self.headers.get("X-Fengling-In-App-Secret") or "")
                    expected_internal = login_security.load_or_create_secret(IN_APP_SECRET_FILE)
                    is_internal = bool(
                        supplied_internal
                        and hmac.compare_digest(supplied_internal, expected_internal)
                    )
                    explicit = bool(incoming.get("explicit"))
                    client_id = ""
                    paired_now = False
                    current_browser_pairing = False
                    if is_internal:
                        if TOKEN_CAPTURE_BLOCK_FILE.exists() and not explicit:
                            self.send_json(409, {"ok": False, "reason": "disconnected",
                                "message": "软件当前已断开连接，请回到风聆Studio重新连接账号。"})
                            return
                        operation = str(incoming.get("operationId") or "")
                        if not operation or not _in_app_login_operation or not hmac.compare_digest(
                            operation, _in_app_login_operation
                        ):
                            self.send_json(409, {"ok": False, "reason": "login-operation-cancelled",
                                                "message": "这次登录已取消，请重新发起连接。"})
                            return
                        source = "in-app-webview-clerk"
                    else:
                        extension_version = str(incoming.get("extensionVersion") or "").strip()
                        if not _version_at_least(extension_version, BROWSER_HELPER_MIN_VERSION):
                            self.send_json(426, {
                                "ok": False,
                                "reason": "extension-too-old",
                                "message": "登录助手版本过旧，请先更新后再连接。",
                                "minimumVersion": BROWSER_HELPER_MIN_VERSION,
                            })
                            return
                        instance_id = incoming.get("extensionInstanceId")
                        if not _browser_helper_install_report_allowed(instance_id):
                            _record_browser_helper(
                                extension_version,
                                instance_id=instance_id,
                                browser_family=incoming.get("browserFamily"),
                            )
                            self.send_json(409, {
                                "ok": False,
                                "reason": "helper-migration-required",
                                "message": "检测到手动安装版登录助手，请卸载后改用商店版。",
                            })
                            return
                        client_id = str(incoming.get("clientId") or "").lower()
                        client_secret = str(incoming.get("clientSecret") or "")
                        pair_ticket = str(incoming.get("pairTicket") or "")
                        bridge_ok, bridge_reason, paired_now, current_browser_pairing = _browser_bridge.inspect_capture(
                            client_id, client_secret, pair_ticket, incoming_sub,
                        )
                        if not bridge_ok:
                            if bridge_reason == "paired-account-conflict":
                                # 已通过该浏览器配对身份校验：如实告诉软件界面，不再只回给助手。
                                _login_issues.record(bridge_reason, incoming_label=_jwt_account_label(token),
                                                     browser_family=_normalize_browser_family(incoming.get("browserFamily")))
                                self.send_json(409, {"ok": False, "reason": bridge_reason,
                                    "message": "此浏览器的 Suno 账号与原连接不一致，请先更换账号再重新连接。"})
                                return
                            messages = {
                                "pairing-required": "请回到风聆Studio点“Google 登录”。",
                                "pairing-expired": "本次连接已超时，请回到风聆Studio重新点“Google 登录”。",
                                "pairing-locked": "本次连接未完成，请回到风聆Studio重试。",
                                "pairing-code-invalid": "本次连接无效，请回到风聆Studio重试。",
                                "invalid-client": "浏览器登录助手配对身份已失效，请回到风聆Studio重新点“Google 登录”。",
                            }
                            self.send_json(403, {
                                "ok": False,
                                "reason": bridge_reason,
                                "message": messages.get(bridge_reason, "浏览器登录助手身份无效，请重新配对。"),
                            })
                            return
                        _record_browser_helper(
                            extension_version,
                            instance_id=incoming.get("extensionInstanceId"),
                            browser_family=incoming.get("browserFamily"),
                        )
                        source = "paired-browser-extension"

                    # “断开连接”后，后台刷新不能自行复活。只有 App 内明确点登录，
                    # 或使用刚生成的一次性配对码，才允许重新建立连接。
                    if TOKEN_CAPTURE_BLOCK_FILE.exists() and not (
                        (is_internal and explicit) or current_browser_pairing
                    ):
                        self.send_json(409, {
                            "ok": False,
                            "reason": "disconnected",
                            "message": "软件当前已断开连接，请回到风聆Studio重新连接账号。",
                        })
                        return
                    existing = read_json(TOKEN_FILE, {}) or {}
                    if _token_account_conflict(existing, token):
                        if not is_internal:
                            _login_issues.record("account-conflict", incoming_label=_jwt_account_label(token),
                                                 browser_family=_normalize_browser_family(incoming.get("browserFamily")))
                        self.send_json(409, {
                            "ok": False,
                            "reason": "account-conflict",
                            "message": "Suno 账号身份与原连接不一致，可能是切换账号或登录方式变化。为防止串号，请先在软件中点“断开 Suno 连接”再重新连接。",
                        })
                        return
                    previous_token = str(existing.get("token") or "")
                    explicit_capture = (is_internal and explicit) or paired_now or current_browser_pairing
                    same_owner = (
                        existing.get("authKind") == ("in-app" if is_internal else "paired-browser")
                        and (is_internal or existing.get("browserClientKey") == _browser_client_key(client_id))
                    )
                    if (previous_token and existing.get("authKind") in {"in-app", "paired-browser"}
                            and not same_owner and not explicit_capture):
                        _login_issues.record("not-current-browser",
                                             browser_family=_normalize_browser_family(incoming.get("browserFamily")))
                        self.send_json(409, {
                            "ok": False, "reason": "not-current-browser",
                            "message": "此页面不是当前连接的登录来源。请从风聆重新连接需要使用的浏览器。",
                        })
                        return
                    if (not explicit_capture and _jwt_subject(previous_token) == incoming_sub
                            and suno_session.advances(previous_token, token)):
                        # Old Suno tabs may finish after a newer capture. Preserve
                        # the newer login and its profile binding; an ignored old
                        # reply must never signal that a pending refresh succeeded.
                        if not is_internal:
                            # 助手收到 200 仍会把这个较旧的 Token 记为页面登录：按它的到期时间判断。
                            _stem_warmup_login_synced(self.server, client_id, incoming_sub, token)
                        self.send_json(200, {
                            "ok": True, "pairedNow": paired_now,
                            "staleSessionIgnored": True, "port": PORT,
                            "accountLabel": _jwt_account_label(previous_token),
                        })
                        return
                    # 只保存上传所需最小字段；不再落盘浏览器网址、项目列表等无关信息。
                    payload = {
                        "token": token,
                        "tokenSource": source,
                        "deviceId": str(incoming.get("deviceId") or "")[:256],
                        "receivedAt": int(time.time() * 1000),
                        "accountSubject": incoming_sub,
                        "authSchema": 3,
                        "authKind": "in-app" if is_internal else "paired-browser",
                        "browserFamily": "" if is_internal else _normalize_browser_family(
                            incoming.get("browserFamily")
                        ),
                        # 只保存随机 clientId 的不可逆摘要，用来把结果页发回完成配对的
                        # 同一浏览器 Profile；不保存 Profile 名称、邮箱或扩展原始 ID。
                        "browserClientKey": "" if is_internal else _browser_client_key(client_id),
                    }
                    if cleanup_protocol.token_account(existing) != cleanup_protocol.token_account(payload):
                        invalidate_cleanup_scan()
                    def persist_capture() -> None:
                        write_json(TOKEN_FILE, payload)
                        try:
                            TOKEN_CAPTURE_BLOCK_FILE.unlink()
                        except FileNotFoundError:
                            pass
                    try:
                        if is_internal:
                            persist_capture()
                        else:
                            _browser_bridge.commit_capture(client_id, client_secret, pair_ticket,
                                incoming_sub, extension_version, persist_capture,
                                require_current=current_browser_pairing)
                            if explicit_capture:
                                _invalidate_in_app_login()
                    except Exception:
                        self.send_json(409, {"ok": False, "reason": "login-save-failed",
                            "message": "本机登录状态未能完整保存，请重试连接；若仍失败，请重启软件后重新连接。"})
                        return
                    try:
                        os.chmod(TOKEN_FILE, 0o600)          # 明文 Suno JWT，禁止同机其他用户读
                        os.chmod(TOKEN_FILE.parent.parent, 0o700)
                    except Exception:
                        pass
                    _login_issues.clear()
                    with _browser_result_condition:
                        job = _browser_refresh_command
                        if (job.get("target") == payload.get("browserClientKey")
                                and suno_session.advances(token, str(job.get("oldToken") or ""))
                                and isinstance(job.get("event"), threading.Event)):
                            job["event"].set()
                    if not is_internal:
                        _stem_warmup_login_synced(self.server, client_id, incoming_sub, token)
                    self.send_json(200, {
                        "ok": True,
                        "pairedNow": paired_now,
                        "accountLabel": _jwt_account_label(token),
                        "port": PORT,
                        "browserName": _BROWSER_FAMILY_APP_NAMES.get(
                            _normalize_browser_family(payload.get("browserFamily")), ""
                        ),
                    })
            except Exception as exc:
                self.send_json(400, {"ok": False, "message": str(exc)})
            return

        # 其余所有写接口（上传/停止/清理/打开链接等）仅允许本机页面调用
        if not self._guard():
            return

        if self.path == "/api/upload/sound-claim":
            payload = self.read_json_body(max_size=1024)
            notification_id = payload.get("notificationId")
            if not isinstance(notification_id, str) or not re.fullmatch(r"[0-9a-f]{32}", notification_id):
                self.send_json(400, {"ok": False, "message": "提示音任务编号无效。"})
                return
            with job_lock:
                claim = getattr(current_job, "claim_completion_sound", None)
                granted = bool(claim(notification_id)) if callable(claim) else False
            self.send_json(200, {"ok": True, "granted": granted})
            return

        if self.path in {"/api/download/start", "/api/download/cancel", "/api/download/cancel-all",
                         "/api/download/retry-failed", "/api/download/support", "/api/download/open-folder"}:
            self._download_post(self.path)
            return

        if self.path in {"/api/download/library/sync", "/api/download/library/cancel", "/api/download/library/delete"}:
            self._suno_library_post(self.path)
            return

        if self.path in {"/api/native/download-status", "/api/native/download-directory",
                         "/api/native/legacy-license-import", "/api/native/legacy-history-import",
                         "/api/native/legacy-license-discover", "/api/native/legacy-license-auto",
                         "/api/native/shutdown-reserve", "/api/native/shutdown-confirm", "/api/native/shutdown-cancel",
                         "/api/native/activate-window", "/api/native/login-begin", "/api/native/login-check"}:
            self._native_post(self.path.rsplit("/", 1)[1])
            return

        if self.path.split("?", 1)[0] == "/api/app/shutdown":
            supplied = str(self.headers.get("X-Fengling-Shutdown-Token") or "")
            if not supplied or not hmac.compare_digest(supplied, SHUTDOWN_TOKEN):
                self.send_json(403, {"ok": False, "message": "forbidden"})
                return
            payload = self.read_json_body()
            expected_instance = str(payload.get("instanceId") or "")
            if expected_instance and expected_instance != INSTANCE_ID:
                self.send_json(409, {"ok": False, "message": "instance changed"})
                return
            interrupt_tasks = payload.get("interruptTasksForInstall") is True
            if interrupt_tasks and expected_instance != INSTANCE_ID:
                self.send_json(409, {"ok": False, "message": "instance required"})
                return
            reason = reserve_app_shutdown(interrupt_tasks_for_install=interrupt_tasks)
            if reason:
                self.send_json(409, {"ok": False, "errorCode": reason,
                                     "message": "当前任务进行中，不能退出。"})
                return
            try:
                self.send_json(202, {"ok": True, "message": "正在关闭老版本"})
            finally:
                threading.Thread(target=_shutdown_after_response, args=(self.server,), daemon=True).start()
            return

        if self.path.startswith("/api/refresh-token"):
            try:
                try:
                    refresh_body = self.read_json_body(max_size=4096)
                except RequestBodyError as exc:
                    self.send_json(exc.status, {"ok": False, "errorCode": exc.code, "message": exc.message})
                    return
                open_browser = isinstance(refresh_body, dict) and refresh_body.get("openBrowser") is True
                result = _refresh_connected_login(timeout_sec=25, open_browser=open_browser)
                if not isinstance(result, dict):
                    result = {"ok": bool(result)}
                # “暂时没刷新到”是可恢复状态，不应在客户日志里制造 HTTP 409 假故障。
                self.send_json(200, result)
            except Exception as exc:
                self.send_json(500, {"ok": False, "message": str(exc)})
            return

        if self.path.startswith("/api/login/pair/start"):
            try:
                supplied = str(self.headers.get("X-Fengling-In-App-Secret") or "")
                expected = login_security.load_or_create_secret(IN_APP_SECRET_FILE)
                if not supplied or not hmac.compare_digest(supplied, expected):
                    self.send_json(403, {"ok": False, "message": "只能在风聆Studio App 内生成配对码。"})
                    return
                body = self.read_json_body()
                if not isinstance(body, dict) or not isinstance(body.get("restart", False), bool):
                    self.send_json(400, {"ok": False, "message": "重新连接参数无效。"})
                    return
                # Keep a capture's current-ticket decision and commit atomic
                # relative to explicit restart. Lock order matches capture.
                with _login_state_lock, _browser_helper_lock:
                    _invalidate_in_app_login()
                    pairing = _browser_bridge.start_pairing(PORT, reuse_pending=not body.get("restart", False))
                    _begin_browser_helper_pairing(reused=bool(pairing.get("reused")))
                    if not pairing.get("reused"):
                        # 新一次连接：旧的拒绝原因若仍成立，助手回传时会立即再次记录。
                        _login_issues.clear()
                if pairing.get("locked"):
                    self.send_json(409, {"ok": False, "reason": "pairing-locked", "message": "本次连接尝试次数已用完。请先保存工作并手动关闭旧的 Suno 连接页面，再点“旧页面已处理，重新开始连接”；无需删除浏览器数据。"})
                    return
                self.send_json(200, {
                    "ok": True,
                    **pairing,
                    "message": "继续本次安全连接，有效期未延长。" if pairing.get("reused") else "安全连接已准备，请在 5 分钟内完成浏览器登录。",
                })
            except Exception as exc:
                self.send_json(400, {"ok": False, "message": f"准备安全连接失败：{exc}"})
            return

        if self.path.startswith("/api/license/clear-local"):
            try:
                if upload_job_running():
                    self.send_json(409, {"ok": False, "message": "歌曲仍在上传，请完成后再更换卡密。"})
                    return
                if license_client is None:
                    raise RuntimeError("授权模块未就绪，请联系客服。")
                license_client.clear_local_license()
                self.send_json(200, {
                    "ok": True,
                    "message": "本机激活信息已清除，可以输入新的卡密。",
                })
            except Exception as exc:
                self.send_json(400, {"ok": False, "message": str(exc)})
            return

        if self.path.startswith("/api/license/activate"):
            try:
                payload = self.read_json_body()
                key = str(payload.get("key") or "").strip()
                if not key:
                    support_id = _new_support_id()
                    customer_error = customer_error_payload(
                        "BAD_REQUEST", "请输入完整卡密。", support_id=support_id
                    )
                    record_support_event(customer_error)
                    self.send_json(400, {
                        "ok": False,
                        "message": customer_error["message"],
                        "errorCode": customer_error["errorCode"],
                        "supportId": support_id,
                        "customerError": customer_error,
                    })
                    return
                if license_client is None:
                    support_id = _new_support_id()
                    customer_error = customer_error_payload(
                        "RUNTIME_REPAIR_REQUIRED",
                        "授权模块未就绪，请重新安装最新版。",
                        support_id=support_id,
                    )
                    record_support_event(customer_error)
                    self.send_json(503, {
                        "ok": False,
                        "message": customer_error["message"],
                        "errorCode": customer_error["errorCode"],
                        "supportId": support_id,
                        "customerError": customer_error,
                    })
                    return
                try:
                    res = license_client.activate_license(key)
                    try:
                        LAST_LICENSE_ERROR_FILE.unlink(missing_ok=True)
                    except Exception:
                        pass
                    self.send_json(200, {"ok": True, "message": getattr(res, "message", "激活成功")})
                except LicenseError as exc:
                    detail_code = str(getattr(exc, "detail_code", "") or "")
                    support_id = _new_support_id()
                    customer_error = customer_error_payload(
                        str(getattr(exc, "error_code", "") or "server_error"),
                        str(exc),
                        support_id=support_id,
                        request_id=str(getattr(exc, "request_id", "") or ""),
                        detail_code=detail_code,
                    )
                    error_payload = {
                        **customer_error,
                        "detailCode": detail_code,
                        "route": _safe_license_route(getattr(exc, "route", "")),
                        "time": now_text(),
                    }
                    try:
                        write_json(LAST_LICENSE_ERROR_FILE, error_payload)
                    except Exception:
                        pass
                    record_support_event(customer_error)
                    self.send_json(200, {
                        "ok": False,
                        "message": customer_error["message"],
                        "errorCode": error_payload["errorCode"],
                        "requestId": error_payload["requestId"],
                        "supportId": support_id,
                        "networkDetail": customer_network_detail(detail_code),
                        "customerError": customer_error,
                    })
            except Exception as exc:
                support_id = _new_support_id()
                customer_error = customer_error_payload(
                    "LOCAL_REQUEST_FAILED",
                    "激活请求没有完成。",
                    support_id=support_id,
                )
                record_support_event(customer_error)
                log(f"[license:{support_id}] unexpected={exc!r}")
                self.send_json(500, {
                    "ok": False,
                    "message": customer_error["message"],
                    "errorCode": customer_error["errorCode"],
                    "supportId": support_id,
                    "customerError": customer_error,
                })
            return

        if self.path.startswith("/api/history-recover-result"):
            try:
                payload = self.read_json_body()
                result = recover_history_result(str(payload.get("id") or ""), auto_open=True)
                self.send_json(200, {"ok": True, **result})
            except Exception as exc:
                self.send_json(400, {"ok": False, "message": str(exc)})
            return

        if self.path.startswith("/api/history-open-url"):
            try:
                payload = self.read_json_body()
                item_id = str(payload.get("id") or "")
                item = get_history_item(item_id)
                if item is None:
                    item = next((entry for entry in _legacy_windows_history_items()
                                 if entry.get("id") == item_id), None)
                if not item:
                    raise RuntimeError("没有找到这条历史记录。")
                if _result_page_pending(item):
                    candidate = str(item.get("songUrlCandidate") or "").strip()
                    if str(item.get("libraryExportStatus") or "").lower() == "retry-needed":
                        start_song_page_followup(
                            str(item.get("id") or ""), candidate, auto_open=True
                        )
                    self.send_json(409, {
                        "ok": False,
                        "reason": "song-page-pending",
                        "message": "歌曲页面仍在同步，生成后会自动打开，请稍后再试。",
                    })
                    return
                # 历史文件属于本地持久数据，也可能来自旧版本或人工修复；
                # 歌曲页必须重新做 Suno 白名单归一化，不能把任意 URL 交给浏览器。
                url = _safe_suno_song_url(item.get("songUrl")) or str(
                    item.get("audioUrl") or ""
                ).strip()
                if not url:
                    raise RuntimeError("这条历史记录没有可打开的链接。")
                if not open_result_url(url):
                    self.send_json(409, {
                        "ok": False,
                        "reason": "paired-browser-unavailable",
                        "message": "请先在完成登录的 Chrome 或 Edge 中打开 Suno 页面，再点一次“打开链接”。",
                    })
                    return
                self.send_json(200, {"ok": True})
            except Exception as exc:
                self.send_json(400, {"ok": False, "message": str(exc)})
            return

        if self.path.startswith("/api/history-open-folder"):
            try:
                payload = self.read_json_body()
                item = get_history_item(str(payload.get("id") or ""))
                if not item:
                    raise RuntimeError("没有找到这条历史记录。")
                folder = str(item.get("workDir") or "")
                if not folder and item.get("sourceListPath"):
                    folder = str(Path(str(item.get("sourceListPath"))).parent)
                if not folder and item.get("sourcePath"):
                    folder = str(Path(str(item.get("sourcePath"))).parent)
                open_path(Path(folder) if folder else RUN_DIR)
                self.send_json(200, {"ok": True})
            except Exception as exc:
                self.send_json(400, {"ok": False, "message": str(exc)})
            return

        if self.path.startswith("/api/history-clear-failed"):
            try:
                result = clear_failed_history()
                self.send_json(200, {"ok": True, **result})
            except Exception as exc:
                self.send_json(400, {"ok": False, "message": str(exc)})
            return

        if self.path.startswith("/api/upload/preflight"):
            try:
                payload = self.read_json_body()
                file_name = str(payload.get("fileName") or "")
                try:
                    file_size = max(0, int(payload.get("fileSize") or 0))
                except (TypeError, ValueError):
                    file_size = 0
                result = run_upload_preflight(file_name=file_name, file_size=file_size)
                self.send_json(200, result)
            except UploadCooldownError as exc:
                self.send_json(429, exc.payload())
            except UploadPreflightError as exc:
                self.send_json(409, exc.payload())
            except Exception as exc:
                support_id = _new_support_id()
                log(f"[preflight:{support_id}] unexpected={exc!r}")
                customer_error = customer_error_payload(
                    "PREFLIGHT_TEMPORARY",
                    "检查暂时没有完成，请稍后重试。",
                    support_id=support_id,
                )
                record_support_event(customer_error)
                self.send_json(503, {
                    "ok": False,
                    "message": customer_error["message"],
                    "errorCode": "PREFLIGHT_TEMPORARY",
                    "action": "retry",
                    "supportId": support_id,
                    "customerError": customer_error,
                })
            return

        if self.path.startswith("/api/start-path"):
            upload_start_reserved = False
            history_id = ""
            try:
                # 先完整读取并解析正文，再占用上传启动预留。慢连接或半包超时
                # 不能把 _job_starting 永久留在 True。
                payload = self.read_json_body()
                reserve_upload_start()
                upload_start_reserved = True
                try:
                    _ensure_licensed()
                except Exception as exc:
                    raise _license_preflight_error(exc) from exc
                try:
                    ensure_upload_login()
                except Exception as exc:
                    raise UploadPreflightError(
                        "SUNO_LOGIN_REQUIRED",
                        "请先连接 Suno 账号，然后再开始上传。",
                        "connect-suno",
                        detail=repr(exc),
                    ) from exc
                ensure_upload_not_cooling()
                audio_path = Path(str(payload.get("path") or "")).expanduser().resolve()
                if not audio_path.exists() or not audio_path.is_file():
                    raise RuntimeError("音频文件不存在。")
                if audio_path.suffix.lower() not in AUDIO_EXTS:
                    raise RuntimeError("只支持 mp3 / wav / m4a / aif / aiff / flac 音频文件。")
                run_upload_preflight(
                    file_name=audio_path.name,
                    file_size=audio_path.stat().st_size,
                    audio_path=audio_path,
                    check_license=False,
                    check_login=False,
                )
                title = str(payload.get("title") or audio_path.stem).strip() or audio_path.stem
                render = bool_from_payload(payload.get("render"), True)
                upload_mode = normalize_upload_mode(payload.get("uploadMode"))
                split_mode = str(payload.get("splitMode") or "smart")
                if split_mode not in ("remote", "smart", "even", "random", "lyric"):
                    split_mode = "lyric"
                target_sec = float_from_payload(payload.get("targetSec"), 5.4, 1.0, 6.0)
                max_sec = max(target_sec, float_from_payload(payload.get("maxSec"), 5.5, 1.0, 6.0))
                search_sec = float_from_payload(payload.get("searchSec"), 1.0, 0.0, 5.0)
                remote_cut_url = str(payload.get("remoteCutUrl") or "").strip()
                remote_fallback = bool_from_payload(payload.get("remoteFallback"), True)
                history_id = add_history_item({
                    "title": title,
                    "status": "running",
                    "message": "从风聆Studio发起上传",
                    "uploadMode": upload_mode,
                    "sourceApp": "风聆Studio",
                    "render": render,
                    "splitMode": split_mode,
                    "targetSec": target_sec,
                    "maxSec": max_sec,
                    "sourcePath": str(audio_path),
                    "sourceListPath": "",
                    "sourceCount": 1,
                    # [2026-07-19 体验修复] ④⑤：记录发起上传时的 Suno 账号标识
                    "accountLabel": str(token_status().get("accountLabel") or ""),
                })
                job = launch_reserved_upload(
                    audio_path,
                    title,
                    render,
                    split_mode,
                    target_sec,
                    max_sec,
                    search_sec,
                    remote_cut_url,
                    remote_fallback,
                    history_id=history_id,
                    upload_mode=upload_mode,
                )
                upload_start_reserved = False
                self.send_json(200, {"ok": True, "historyId": history_id,
                                     "notificationId": getattr(job, "notification_id", "")})
            except UploadCooldownError as exc:
                if upload_start_reserved:
                    release_upload_start()
                self.send_json(429, exc.payload())
            except UploadPreflightError as exc:
                if upload_start_reserved:
                    release_upload_start()
                record_support_event(exc.payload()["customerError"])
                self.send_json(409, exc.payload())
            except Exception as exc:
                if upload_start_reserved:
                    release_upload_start()   # 只释放本请求自己拿到的占位
                code, message = classify_failure(str(exc))
                support_id = _new_support_id()
                customer_error = customer_error_payload(
                    code,
                    message if code != "UNKNOWN" else "上传没有启动，请稍后重试。",
                    support_id=support_id,
                )
                record_support_event(customer_error)
                if history_id:
                    update_history_item(
                        history_id,
                        status="failed",
                        message=customer_error["message"],
                        failureCode=code,
                        supportId=support_id,
                        reasonDetails={
                            "stage": customer_error["stage"],
                            "retryable": customer_error["retryable"],
                            "recommendedActions": customer_error["actions"],
                        },
                        finishedAt=now_text(),
                        exitCode=None,
                    )
                log(f"[start-path:{support_id}] code={code} detail={exc!r}")
                self.send_json(400, {
                    "ok": False,
                    "message": customer_error["message"],
                    "errorCode": code,
                    "action": "retry",
                    "supportId": support_id,
                    "customerError": customer_error,
                })
            return

        if self.path.startswith("/api/lyrics-convert"):
            try:
                size = int(self.headers.get("Content-Length") or "0")
                payload = json.loads(self.rfile.read(size).decode("utf-8", errors="replace"))
                lyrics = str(payload.get("lyrics") or "").strip()
                mode = str(payload.get("mode") or "mandarin_pinyin").strip().lower()
                song_title = str(payload.get("song_title") or "").strip()
                # fetch_lyrics 用歌名抓歌词，允许 lyrics 为空（歌名可写在输入框）
                if not lyrics and mode != "fetch_lyrics":
                    raise RuntimeError("请先粘贴歌词。")
                # 1) 优先走服务端（拿全 8 种，含 homophone 同音字改写）
                if mode in SERVER_LYRICS_MODES:
                    try:
                        result = _lyrics_convert_server(mode, lyrics, song_title)
                        self.send_json(200, {"ok": True, "result": result, "source": "server"})
                        return
                    except Exception as server_exc:
                        # 2) 服务端不可用/未授权 → 本地兜底（仅 4 种）
                        if mode in LOCAL_LYRICS_MODES and lyrics:
                            try:
                                log(f"lyrics server failed, fallback local: {server_exc}")
                            except Exception:
                                pass
                            local_result = lyrics_converter.convert_lyrics(lyrics, mode)
                            self.send_json(200, {
                                "ok": True,
                                "result": local_result,
                                "source": "local",
                                "notice": "服务端不可用，已用本地转换（部分高级模式仅服务端支持）。",
                            })
                            return
                        raise RuntimeError(f"服务端不可用：{server_exc}")
                # 未知模式 → 交给本地转换（会抛不支持的模式错误）
                result = lyrics_converter.convert_lyrics(lyrics, mode)
                self.send_json(200, {"ok": True, "result": result, "source": "local"})
            except Exception as exc:
                self.send_json(400, {"ok": False, "message": str(exc)})
            return

        if self.path.startswith("/api/covers"):
            try:
                ensure_upload_login()
                payload = self.read_json_body()
                ids = payload.get("renderIds") or []
                if isinstance(ids, str):
                    ids = [ids]
                data = run_backend_json(["--find-covers", ",".join(str(x) for x in ids if x)], timeout=120)
                self.send_json(200, {"ok": True, **data})
            except Exception as exc:
                self.send_json(400, {"ok": False, "message": str(exc)})
            return

        if self.path.startswith("/api/cleanup-scan"):
            try:
                payload = self.read_json_body()
                data = run_online_cleanup("scan", reset=payload.get("reset") is True)
                self.send_json(200 if data.get("ok") else 400, data)
            except Exception as exc:
                self.send_json(400, {"ok": False, "message": str(exc)})
            return

        if self.path == "/api/cleanup-status":
            self.send_json(200, online_cleanup_status())
            return

        if self.path == "/api/cleanup-cancel":
            cancel_online_cleanup()
            self.send_json(200, {"ok": True, "message": "正在停止后续操作；当前请求结束后会显示结果。"})
            return

        if self.path.startswith("/api/local-temp-clean"):
            # [2026-07-19 体验修复] ⑨：一键清理本地临时文件（有任务在跑会拒绝）
            try:
                result = clean_local_temp()
                self.send_json(200, {"ok": True, **result})
            except Exception as exc:
                self.send_json(400, {"ok": False, "message": str(exc)})
            return

        if self.path.startswith("/api/cleanup-delete"):
            try:
                payload = self.read_json_body()
                data = run_online_cleanup("delete", str(payload.get("scanId") or ""))
                self.send_json(200 if data.get("ok") else 400, data)
            except Exception as exc:
                self.send_json(400, {"ok": False, "message": str(exc)})
            return

        if self.path.startswith("/api/support/open"):
            support_url = _safe_customer_support_url()
            if not support_url:
                self.send_json(404, {"ok": False, "message": "当前版本未配置在线客服入口，请复制诊断信息后发给客服。"})
                return
            if open_url(support_url):
                self.send_json(200, {"ok": True, "message": "已打开智能客服。"})
            else:
                self.send_json(500, {"ok": False, "message": "暂时无法打开智能客服，请复制诊断信息后手动发送。"})
            return

        if self.path.startswith("/api/support/self-check"):
            try:
                check = run_support_self_check(live_checks=True)
                self.send_json(200, {
                    "ok": True,
                    "conclusion": check.get("conclusion") or "",
                    "supportText": check.get("supportText") or "",
                    "supportAvailable": bool(_safe_customer_support_url()),
                    "message": "自检完成，已生成可发给智能客服的排障信息。",
                })
            except Exception as exc:
                support_id = _new_support_id()
                log(f"[support-self-check:{support_id}] unexpected={exc!r}")
                self.send_json(500, {
                    "ok": False,
                    "message": "自检暂时没有完成，请重试或直接导出完整诊断报告。",
                    "supportId": support_id,
                })
            return

        if self.path.startswith("/api/support/export"):
            try:
                report = export_diagnostic_report(self_check=run_support_self_check(live_checks=True))
                try:
                    if compat.IS_WINDOWS:
                        compat.reveal_in_folder(report)
                    else:
                        subprocess.Popen(
                            ["/usr/bin/open", "-R", str(report)],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                except Exception:
                    open_path(report.parent)
                self.send_json(200, {
                    "ok": True,
                    "fileName": report.name,
                    "message": "诊断报告已导出，请把这个 ZIP 发给客服。",
                })
            except Exception as exc:
                self.send_json(400, {"ok": False, "message": f"导出诊断报告失败：{exc}"})
            return

        if self.path.startswith("/api/update/check"):
            if compat.IS_WINDOWS:
                url = "https://gnmusic.cn/download/"
                message = "Windows 版请到官网下载新版，并核对官网标注的版本。"
                if not open_url(url):
                    message += "\n" + url
                self.send_json(200, {"ok": True, "manualDownload": True, "message": message})
                return
            # 体验版（BUILD_DISABLE_AUTO_UPDATE=True）连手动检查也不发请求，避免干扰正式版更新通道
            try:
                import build_config
                if getattr(build_config, "BUILD_DISABLE_AUTO_UPDATE", False):
                    self.send_json(200, {"ok": True, **update_status_payload(), "message": "体验版已关闭更新检查"})
                    return
            except Exception:
                pass
            info = _check_update_once()
            self.send_json(200, {"ok": True, **info})
            return

        if self.path.startswith("/api/update/install"):
            try:
                info = start_auto_update()
                self.send_json(200, {"ok": True, **info})
            except Exception as exc:
                self.send_json(400, {"ok": False, "message": str(exc)})
            return

        if self.path == "/api/update/cancel":
            result = cancel_update_download()
            self.send_json(200 if result["ok"] else 409, result)
            return

        if self.path.startswith("/api/update/open"):
            # 打开服务端下发（已缓存、可信）的下载地址，让用户手动下载。
            # 只用后台缓存的 URL，不信任前端传入，避免被诱导打开任意链接。
            info = update_status_payload()
            url = str(info.get("downloadUrl") or "").strip()
            if url.startswith("http://") or url.startswith("https://"):
                try:
                    open_url(url)
                    self.send_json(200, {"ok": True})
                except Exception as exc:
                    self.send_json(200, {"ok": False, "message": str(exc)})
            else:
                self.send_json(200, {"ok": False, "message": "暂无有效下载地址。"})
            return
        if self.path.startswith("/api/open-result"):
            url, pending_message = latest_result_target()
            if pending_message:
                self.send_json(409, {
                    "ok": False,
                    "reason": "song-page-pending",
                    "message": pending_message,
                })
                return
            target_url = url or "https://suno.com/studio"
            opened = open_result_url(target_url)
            payload = {"ok": bool(opened), "url": target_url}
            if not opened:
                payload["reason"] = "paired-browser-unavailable"
                payload["message"] = (
                    "请先在完成登录的 Chrome 或 Edge 中打开 Suno 页面，再点一次“打开结果”。"
                    if connected_browser_client_key()
                    else "系统未能打开浏览器，请确认 Chrome、Edge 或默认浏览器可用。"
                )
            self.send_json(200 if opened else 409, payload)
            return
        if self.path.startswith("/api/clear-token"):
            # 上传进行中切换 Suno 账号会立即撤销当前 token，
            # 必然把正在运行的任务变成 401/中断。在任务结束前硬拦截。
            if upload_job_running():
                self.send_json(409, {
                    "ok": False,
                    "errorCode": "upload_in_progress",
                    "message": "歌曲正在上传，现在不能断开 Suno 连接。请等上传完成，或先停止当前任务。",
                })
                return
            with _login_state_lock:
                _invalidate_in_app_login()
                invalidate_cleanup_scan()
                try:
                    TOKEN_FILE.unlink()
                except FileNotFoundError:
                    pass
                _browser_bridge.revoke_all()
                write_json(TOKEN_CAPTURE_BLOCK_FILE, {"blockedAt": int(time.time())})
                _login_issues.clear()
            callback_result: dict[str, Any] = {"ok": True}
            callback = _token_disconnect_callback
            if callback is not None:
                try:
                    raw = callback()
                    if isinstance(raw, dict):
                        callback_result = raw
                    else:
                        callback_result = {"ok": bool(raw)}
                except Exception as exc:
                    # 真实异常只进本机日志，不把完整路径或系统细节
                    # 透传给客户页面。
                    log(f"token disconnect callback failed: {type(exc).__name__}")
                    callback_result = {
                        "ok": False,
                        "message": "Suno 连接已断开，但本机登录缓存未完全清除。请彻底退出软件后重试。",
                    }
            callback_ok = bool(callback_result.get("ok"))
            self.send_json(200 if callback_ok else 409, {
                "ok": callback_ok,
                "loginWindowCleared": bool(callback_result.get("ok")),
                "errorCode": "" if callback_ok else "login_cache_clear_failed",
                "message": (
                    "已断开 Suno 连接；浏览器配对和内置登录缓存已清除。"
                    if callback_ok
                    else str(callback_result.get("message") or "Suno 连接已断开，但本机登录缓存未完全清除，请彻底退出软件后重试。")
                ),
            })
            return
        if self.path.startswith("/api/browser/get-chrome"):
            # 没有 Chrome/Edge 的客户：只用系统默认浏览器打开 Chrome 官方下载页，
            # 不下载、不安装任何东西。
            opened = open_url(CHROME_DOWNLOAD_URL)
            self.send_json(200 if opened else 409, {
                "ok": bool(opened),
                "message": ("已打开 Chrome 官方下载页。装好 Chrome 后回到风聆，点「连接 Suno 账号」→「Google 登录」。"
                            if opened else "没能打开浏览器。请手动访问 google.cn/chrome 下载 Chrome，或改用「邮箱登录」。"),
            })
            return
        if self.path.startswith("/api/browser-extension/install"):
            try:
                result = install_browser_helper()
                self.send_json(200, {"ok": True, **result})
            except Exception as exc:
                self.send_json(400, {"ok": False, "message": str(exc)})
            return
        if self.path.startswith("/api/browser-extension/manage"):
            try:
                status = google_login_browser_status()
                if not status.get("supported"):
                    raise RuntimeError(UNSUPPORTED_GOOGLE_LOGIN_MESSAGE)
                if not open_browser_extension_manager(str(status.get("name") or "")):
                    raise RuntimeError("无法打开扩展管理页，请从浏览器菜单进入扩展管理。")
                self.send_json(200, {
                    "ok": True,
                    "message": "已打开扩展管理页。请删除旧的手动安装版，只保留商店版登录助手。",
                })
            except Exception as exc:
                self.send_json(400, {"ok": False, "message": str(exc)})
            return
        if self.path.startswith("/api/browser-extension/store"):
            # 兼容旧页面调用；仅在明确 store 模式下可用，bundled 模式绝不误开商店。
            try:
                open_browser_helper_store()
                self.send_json(200, {
                    "ok": True,
                    "message": "已在当前浏览器打开登录助手安装页。安装完成后请刷新 Suno 页面。",
                })
            except Exception as exc:
                self.send_json(400, {"ok": False, "message": str(exc)})
            return
        if self.path.startswith("/api/browser-extension/export"):
            try:
                target = export_browser_extension()
                self.send_json(200, {
                    "ok": True,
                    "path": str(target),
                    "message": (
                        "登录助手已准备好。手动安装前必须先卸载浏览器里现有的风聆Studio登录助手，"
                        "避免两个助手同时运行；请按客服指引完成后再点一次“Google 登录”。"
                    ),
                })
            except Exception as exc:
                self.send_json(400, {"ok": False, "message": str(exc)})
            return
        if self.path.startswith("/api/stop"):
            stopped = stop_current_job("收到停止请求")
            self.send_json(200, {"ok": True, "stopped": stopped})
            return
        if self.path.startswith("/api/start"):
            upload_start_reserved = False
            history_id = ""
            form = None
            batch_dir: Optional[Path] = None
            batch_handed_off = False
            try:
                # multipart 也必须在占用启动预留之前读完；Handler 的 socket
                # timeout 会中止半包请求，异常路径没有预留需要释放。
                # 冷却状态是纯本机只读门禁，先返回它可避免客户在已知不可上传
                # 时仍发送大音频；reserve_upload_start 内会在解析后再次核对。
                early_cooldown = upload_cooldown_status()
                if early_cooldown.get("active"):
                    raise UploadCooldownError(early_cooldown)
                form = build_form(self.rfile, self.headers)
                reserve_upload_start()
                upload_start_reserved = True
                try:
                    _ensure_licensed()
                except Exception as exc:
                    raise _license_preflight_error(exc) from exc
                try:
                    ensure_upload_login()
                except Exception as exc:
                    raise UploadPreflightError(
                        "SUNO_LOGIN_REQUIRED",
                        "请先连接 Suno 账号，然后再开始上传。",
                        "connect-suno",
                        detail=repr(exc),
                    ) from exc
                ensure_upload_not_cooling()
                raw_items = form["audio"] if "audio" in form else None
                file_items = raw_items if isinstance(raw_items, list) else ([raw_items] if raw_items is not None else [])
                file_items = [item for item in file_items if getattr(item, "file", None) is not None]
                if not file_items:
                    raise RuntimeError("没有收到音频文件。")
                stamp = time.strftime("%Y%m%d-%H%M%S")
                requested_upload_mode = str(form.getfirst("uploadMode") or "fast").strip().lower()
                upload_mode = "presplit" if requested_upload_mode == "presplit" else normalize_upload_mode(requested_upload_mode)
                first_original = sanitize_filename(getattr(file_items[0], "filename", "") or "audio")
                title = str(form.getfirst("title") or Path(first_original).stem).strip() or Path(first_original).stem
                render = str(form.getfirst("render") or "1") == "1"
                split_mode = str(form.getfirst("splitMode") or "smart")
                if split_mode not in ("remote", "smart", "even", "random", "lyric"):
                    split_mode = "lyric"
                target_sec = max(1.0, min(6.0, float(form.getfirst("targetSec") or "5.4")))
                max_sec = max(target_sec, min(6.0, float(form.getfirst("maxSec") or "5.5")))
                search_sec = max(0.0, min(5.0, float(form.getfirst("searchSec") or "1.0")))
                remote_cut_url = str(form.getfirst("remoteCutUrl") or "").strip()
                remote_fallback = str(form.getfirst("remoteFallback") or "1") == "1"
                audio_for_job: Optional[Path] = None
                source_list_path: Optional[Path] = None
                history_source_path = ""
                history_source_count = len(file_items)
                if upload_mode == "presplit":
                    batch_dir = UPLOAD_DIR / f"{stamp}_pre_split"
                    batch_dir.mkdir(parents=True, exist_ok=True)
                    try:
                        source_rows = []
                        for index, item in enumerate(file_items, start=1):
                            original = sanitize_filename(getattr(item, "filename", "") or f"part{index:02d}.wav")
                            dest = batch_dir / f"{index:03d}_{original}"
                            with dest.open("wb") as out:
                                shutil.copyfileobj(item.file, out)
                            source_rows.append({"index": index, "path": str(dest), "name": original})
                        source_list_path = batch_dir / "source_list.json"
                        write_json(source_list_path, {"mode": "pre-split-upload", "files": source_rows})
                    except Exception:
                        shutil.rmtree(batch_dir, ignore_errors=True)
                        batch_dir = None
                        raise
                    history_source_path = str(batch_dir)
                else:
                    if len(file_items) != 1:
                        raise RuntimeError("单文件自动切片模式只能选择 1 个音频文件。")
                    original = sanitize_filename(getattr(file_items[0], "filename", "") or "audio")
                    dest = UPLOAD_DIR / f"{stamp}_{original}"
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    with dest.open("wb") as out:
                        shutil.copyfileobj(file_items[0].file, out)
                    audio_for_job = dest
                    history_source_path = str(dest)
                    try:
                        run_upload_preflight(
                            file_name=original,
                            file_size=dest.stat().st_size,
                            audio_path=dest,
                            check_license=False,
                            check_login=False,
                        )
                    except Exception:
                        try:
                            dest.unlink()
                        except OSError:
                            pass
                        raise
                history_id = add_history_item({
                    "title": title,
                    "status": "running",
                    "message": "上传已开始",
                    "uploadMode": upload_mode,
                    "render": render,
                    "splitMode": split_mode,
                    "targetSec": target_sec,
                    "maxSec": max_sec,
                    "sourcePath": history_source_path,
                    "sourceListPath": str(source_list_path) if source_list_path else "",
                    "sourceCount": history_source_count,
                    # [2026-07-19 体验修复] ④⑤：记录发起上传时的 Suno 账号标识
                    "accountLabel": str(token_status().get("accountLabel") or ""),
                })
                job = launch_reserved_upload(
                    audio_for_job,
                    title,
                    render,
                    split_mode,
                    target_sec,
                    max_sec,
                    search_sec,
                    remote_cut_url,
                    remote_fallback,
                    source_list_path=source_list_path,
                    history_id=history_id,
                    upload_mode=upload_mode,
                )
                upload_start_reserved = False
                batch_handed_off = True
                self.send_json(200, {"ok": True, "historyId": history_id,
                                     "notificationId": getattr(job, "notification_id", "")})
            except UploadCooldownError as exc:
                if upload_start_reserved:
                    release_upload_start()
                self.send_json(429, exc.payload())
            except UploadPreflightError as exc:
                if upload_start_reserved:
                    release_upload_start()
                record_support_event(exc.payload()["customerError"])
                self.send_json(409, exc.payload())
            except Exception as exc:
                if upload_start_reserved:
                    release_upload_start()
                code, message = classify_failure(str(exc))
                support_id = _new_support_id()
                log(f"[start:{support_id}] code={code} detail={exc!r}")
                customer_error = customer_error_payload(
                    code,
                    message if code != "UNKNOWN" else "上传没有启动，请稍后重试。",
                    support_id=support_id,
                )
                record_support_event(customer_error)
                if history_id:
                    update_history_item(
                        history_id,
                        status="failed",
                        message=customer_error["message"],
                        failureCode=code,
                        supportId=support_id,
                        reasonDetails={
                            "stage": customer_error["stage"],
                            "retryable": customer_error["retryable"],
                            "recommendedActions": customer_error["actions"],
                        },
                        finishedAt=now_text(),
                        exitCode=None,
                    )
                self.send_json(400, {
                    "ok": False,
                    "message": customer_error["message"],
                    "errorCode": code,
                    "action": "retry",
                    "supportId": support_id,
                    "customerError": customer_error,
                })
            finally:
                if batch_dir is not None and not batch_handed_off:
                    shutil.rmtree(batch_dir, ignore_errors=True)
                close_form = getattr(form, "close", None)
                if callable(close_form):
                    close_form()
            return
        self.send_json(404, {"ok": False, "message": "接口不存在。"})


class Server(ThreadingHTTPServer):
    allow_reuse_address = True


def ping_existing() -> Optional[dict[str, Any]]:
    try:
        with manual_upgrade.loopback_open(f"http://{HOST}:{PORT}/api/status", timeout=0.8) as resp:
            if resp.status != 200:
                return None
            data = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
            return data if isinstance(data, dict) else None
    except Exception:
        return None


def _existing_engine_compatible(info: Optional[dict[str, Any]]) -> bool:
    return bool(
        info
        and str(info.get("appVersion") or "") == APP_VERSION
        and int(info.get("engineProtocol") or 0) == 2
    )


def _start_license_guard_background():
    """外部授权不阻塞本机窗口；上传/下载仍各自执行原有授权检查。"""
    guard = license_guard
    if guard is None:
        return None
    def initialize():
        try:
            guard.initialize()
        except (Exception, SystemExit):
            # 不在守护线程中退出 UI。硬模式的业务 checkpoint 仍拒绝未初始化状态。
            pass
    worker = threading.Thread(target=initialize, daemon=True, name="license-initialization")
    worker.start()
    return worker


def main() -> int:
    DATA_ROOT.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(DATA_ROOT, 0o700)   # 存放明文 token / 上传历史，限本人可读
    except Exception:
        pass
    _migrate_legacy_data_root()
    if "--self-test" in sys.argv:
        print(json.dumps({
            "ok": True,
            "appRoot": str(DATA_ROOT),
            "backend": BACKEND.exists(),
            "url": f"http://{HOST}:{PORT}/",
        }, ensure_ascii=False, indent=2))
        return 0
    headless = bool(os.environ.get("JINYIN_NO_BROWSER"))  # 被风聆Studio后台拉起时不弹浏览器页
    existing = ping_existing()
    if existing:
        if not _existing_engine_compatible(existing):
            log(
                "检测到旧版风聆Studio仍在运行；请彻底退出旧版后重新打开。"
                f" 当前={existing.get('appVersion') or '未知'}，需要={APP_VERSION}"
            )
            return 3
        if not headless:
            open_url(f"http://{HOST}:{PORT}/")
        return 0
    _start_license_guard_background()
    start_update_check()
    server = Server((HOST, PORT), Handler)
    initialize_stems(server)
    _write_runtime_instance()
    log(f"started {APP_NAME} {APP_VERSION} on http://{HOST}:{PORT}/")
    reconcile_interrupted_history()
    resume_song_page_followups()
    if not headless:
        open_url(f"http://{HOST}:{PORT}/")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if _download_manager is not None:
            _download_manager.shutdown()
        if _suno_library_manager is not None:
            _suno_library_manager.shutdown()
        server.stem_jobs.close()
        if getattr(server, "stem_exports", None) is not None:
            server.stem_exports.clear()
        server.server_close()
        _remove_runtime_instance()
    return 0


def run_server_background():
    """在当前进程内起本地服务（供 pywebview 打包版调用，避免依赖外部 python 子进程）。
    返回 server 对象；若已有实例在跑则返回 None。"""
    DATA_ROOT.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(DATA_ROOT, 0o700)
    except Exception:
        pass
    _migrate_legacy_data_root()
    existing = ping_existing()
    if existing:
        if _existing_engine_compatible(existing):
            return None
        raise RuntimeError(
            ("检测到旧版风聆Studio仍在运行，请先关闭旧版窗口，" if compat.IS_WINDOWS else
             "检测到旧版风聆Studio仍在运行，请先用 Command+Q 彻底退出旧版，")
            + f"再重新打开 {APP_VERSION}。"
        )
    start_update_check()
    server = Server((HOST, PORT), Handler)
    initialize_stems(server)
    _write_runtime_instance()
    log(f"started {APP_NAME} {APP_VERSION} (in-process) on http://{HOST}:{PORT}/")
    reconcile_interrupted_history()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    _start_license_guard_background()
    resume_song_page_followups()
    return server


if __name__ == "__main__":
    raise SystemExit(main())
