#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""手动升级防装错：实例协商、DMG 自安装和旧副本清理。

本模块只依赖 Python 标准库，便于在启动最早阶段调用。任何会结束进程或
移动 App 的动作都经过严格身份核验；未知端口占用者永远不会被结束。
"""
from __future__ import annotations

import ctypes
import errno
import hashlib
import platform_compat as compat
from platform_compat import fcntl
import json
import math
import os
import platform
import plistlib
import re
import shutil
import signal
import socket
import stat
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

try:
    import channel_config
except Exception:
    channel_config = None  # type: ignore

APP_NAME = "风聆Studio"
APP_BUNDLE_ID = channel_config.BUNDLE_ID if channel_config is not None else "com.fengling.studio.uploader"
LEGACY_BUNDLE_IDS = set(channel_config.LEGACY_BUNDLE_IDS if channel_config is not None else ())
DEFAULT_PORT = int(channel_config.DEFAULT_PORT if channel_config is not None else 23940)
FALLBACK_PORT_START = 23950
FALLBACK_PORT_END = 24049
_DATA_ROOT = channel_config.DATA_ROOT if channel_config is not None else Path.home() / "Library" / "Application Support" / APP_NAME
RUNTIME_ROOT = _DATA_ROOT / "runtime"
UPDATER_MARKER = _DATA_ROOT / "updater" / "restart-intent.json"
FAMILY_PRIMARY = "f65b387a901b4e709ec6ad247c03e7aa"
FAMILY_ALTERNATE = "90231ec73f4d487991ea45ad6fe4a2c6"
FORMAL_BUNDLE_FAMILIES = {
    # The shared ID also covers officially signed pre-isolation releases.
    "com.fengling.studio.uploader": frozenset({FAMILY_PRIMARY, FAMILY_ALTERNATE}),
    "com.fengling.studio.uploader.b90231": frozenset({FAMILY_ALTERNATE}),
}
_launch_lock = threading.Lock()
_launched_apps: dict[str, tuple[Any, str, float]] = {}


class UpgradeError(RuntimeError):
    pass


class InstallFailure(UpgradeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def install_error_details(exc: Exception) -> tuple[str, str]:
    """只映射到固定客服文案，不把系统命令、路径或服务端原文交给界面。"""
    if isinstance(exc, InstallFailure):
        return exc.code, str(exc)
    text = str(exc)
    cases = (
        (("另一次软件更新", "另一个安装"), "INSTALL_BUSY", "另一个安装或更新正在进行，请等它完成后再安装，不要反复点击。"),
        (("已取消切换",), "INSTALL_CANCELLED", "已取消安装，原有软件保持不变。"),
        (("版本较旧", "检测到更新的正式版本"), "INSTALL_OLDER_PACKAGE", "这份安装包比电脑上的版本旧。请重新下载最新安装包，无需删除卡密或历史记录。"),
        (("同名的其他软件", "无法确认的同名软件", "无法安全切换"), "INSTALL_TARGET_UNVERIFIED", "“应用程序”中的同名软件无法确认，暂未覆盖。请复制安装排障信息联系客服，不要自行删除数据。"),
        (("没有获得替换权限",), "INSTALL_PERMISSION", "没有获得安装权限。请重试，并在 macOS 的授权弹窗中确认。不要把电脑密码发给客服。"),
        (("仍在运行", "仍有窗口在运行", "无法移入废纸篓"), "INSTALL_OLD_PROCESS_BUSY", "旧版尚未完全退出，本次未能完成替换。请退出旧版后重试；仍失败请复制排障信息联系客服。"),
        (("架构", "芯片"), "INSTALL_WRONG_ARCH", "这份安装包不适合当前电脑芯片。请在苹果菜单“关于本机”查看芯片，再下载 Apple 芯片版或 Intel 版。"),
        (("签名", "安全校验", "身份", "缺少版本信息"), "INSTALL_PACKAGE_INVALID", "安装包没有通过完整性或身份检查。请重新下载原始安装包；不要关闭系统安全检查。"),
        (("没有成功打开", "没有正常启动"), "INSTALL_OPEN_FAILED", "软件未能正常打开。请从“应用程序”再试一次；仍失败请复制安装排障信息联系客服。"),
        # 2.8.1：以前这两类都落到兜底的 INSTALL_CHECK_FAILED，客服看不出是哪一步。
        (("安全验证",), "INSTALL_GATEKEEPER_REJECTED",
         "macOS 安全检查没有通过安装副本。请再点一次安装；仍不行，把安装包里的“风聆Studio”拖进“应用程序”，再从“应用程序”打开。"),
        (("校验超时",), "INSTALL_VERIFY_TIMEOUT",
         "系统校验安装包用时太长。请关掉其他大软件后再点一次安装；仍不行，把安装包里的“风聆Studio”拖进“应用程序”，再从“应用程序”打开。"),
        (("版本不匹配",), "INSTALL_PACKAGE_INVALID", "安装包没有通过完整性或身份检查。请重新下载原始安装包；不要关闭系统安全检查。"),
    )
    for markers, code, message in cases:
        if any(marker in text for marker in markers):
            return code, message
    return "INSTALL_CHECK_FAILED", "安装检查未完成。请重试；仍失败请复制安装排障信息联系客服。"


def installation_record_path(target: Path) -> Path:
    """两个正式系列共用目标级事务锁；只存本机安装元数据，不存客户信息。"""
    root = Path.home() / "Library" / "Application Support" / "FenglingInstaller"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if root.is_symlink() or root.stat().st_uid != os.getuid():
        raise InstallFailure("INSTALL_STATE_UNSAFE", "安装记录位置异常，已停止操作，请联系客服。")
    os.chmod(root, 0o700)
    key = hashlib.sha256(str(Path(target).absolute()).encode()).hexdigest()[:32]
    return root / (key + ".json")


@contextmanager
def installation_lock(target: Path, timeout: float = 1.0):
    path = installation_record_path(target).with_suffix(".lock")
    fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise InstallFailure("INSTALL_BUSY", "另一个安装或更新正在进行，请等它完成后再试。")
                time.sleep(.1)
        yield
    finally:
        os.close(fd)


def _save_install_record(target: Path, record: dict[str, Any]) -> None:
    path = installation_record_path(target)
    temporary = path.with_suffix(".tmp-" + uuid.uuid4().hex)
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as out:
            json.dump(record, out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


def install_preflight(source: Path, target: Path) -> int:
    if source.is_symlink() or target.is_symlink():
        raise InstallFailure("INSTALL_PATH_UNSAFE", "安装位置是替身或链接，请重新打开原始安装包。")
    size = sum(item.stat().st_size for item in source.rglob("*") if item.is_file() and not item.is_symlink())
    needed = size + max(256 * 1024 * 1024, size // 5)
    parent = target.parent
    while not parent.exists():
        parent = parent.parent
    if shutil.disk_usage(parent).free < needed:
        raise InstallFailure("INSTALL_DISK_FULL", f"磁盘剩余空间不足。请至少腾出 {needed / 1073741824:.1f} GB 空间，再点“重新安装”；无需重新下载。")
    return needed


class StartupError(RuntimeError):
    """Stable, customer-safe startup failure; never include raw network replies."""
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class _NoLocalRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def loopback_open(request, timeout: float = 1.2):
    """Private IPC never inherits internet proxies or follows redirects."""
    url = request.full_url if isinstance(request, urllib.request.Request) else str(request)
    parsed = urllib.parse.urlsplit(url)
    if (parsed.scheme != "http" or parsed.hostname != "127.0.0.1"
            or parsed.username is not None or parsed.password is not None):
        raise ValueError("non-loopback IPC destination")
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _NoLocalRedirect()
    ).open(request, timeout=timeout)


@dataclass(frozen=True)
class PortDecision:
    action: str
    owner_version: str = ""
    display_version: str = ""
    reason: str = ""


@dataclass(frozen=True)
class AppCopy:
    path: Path
    version: str
    display_path: str


@contextmanager
def exclusive_local_lock(name: str, timeout: float = 15.0):
    RUNTIME_ROOT.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(RUNTIME_ROOT, 0o700)
    except OSError:
        pass
    path = RUNTIME_ROOT / f"{re.sub(r'[^A-Za-z0-9_.-]', '-', name)}.lock"
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    deadline = time.time() + max(0.0, timeout)
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.time() >= deadline:
                    raise UpgradeError("另一个安装或启动操作正在进行，请稍后再试。")
                time.sleep(0.1)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def version_key(value: str) -> tuple[int, ...]:
    base = str(value or "").split("-", 1)[0]
    parts = [int(piece) for piece in re.findall(r"\d+", base)]
    return tuple(parts or [0])


def compare_versions(left: str, right: str) -> int:
    a, b = list(version_key(left)), list(version_key(right))
    size = max(len(a), len(b))
    a.extend([0] * (size - len(a)))
    b.extend([0] * (size - len(b)))
    base_compare = (a > b) - (a < b)
    if base_compare:
        return base_compare

    def prerelease(value: str) -> tuple[int, int]:
        text = str(value or "").lower()
        if "-" not in text:
            return (4, 0)  # 正式版高于所有同主版本测试包
        suffix = text.split("-", 1)[1]
        number_match = re.search(r"\d+", suffix)
        number = int(number_match.group(0)) if number_match else 0
        if suffix.startswith("rc"):
            return (3, number)
        if suffix.startswith("beta"):
            return (2, number)
        if suffix.startswith("alpha"):
            return (1, number)
        return (0, number)

    left_pre, right_pre = prerelease(left), prerelease(right)
    return (left_pre > right_pre) - (left_pre < right_pre)


def enclosing_app_bundle(*candidates: Path | str) -> Optional[Path]:
    """保留原始路径，不 resolve；否则会漏掉 /Volumes 与 AppTranslocation。"""
    for candidate in candidates:
        if not candidate:
            continue
        probe = Path(candidate).expanduser().absolute()
        for item in (probe, *probe.parents):
            if item.suffix.lower() == ".app":
                return item
    return None


def is_install_only_path(app_path: Path | str | None) -> bool:
    if not app_path:
        return False
    raw = str(Path(app_path).expanduser().absolute())
    return raw.startswith("/Volumes/") or "/AppTranslocation/" in raw


def read_bundle_info(app_path: Path | str) -> dict[str, Any]:
    try:
        with (Path(app_path) / "Contents" / "Info.plist").open("rb") as handle:
            data = plistlib.load(handle)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def bundle_version(app_path: Path | str) -> str:
    info = read_bundle_info(app_path)
    return str(info.get("CFBundleShortVersionString") or info.get("CFBundleVersion") or "").strip()


def bundle_identifier(app_path: Path | str) -> str:
    return str(read_bundle_info(app_path).get("CFBundleIdentifier") or "").strip()


def bundle_family(app_path: Path | str) -> str:
    """只用于本机隔离判断，绝不发往接口或展示给客户。"""
    app = Path(app_path)
    family = str(read_bundle_info(app).get("FenglingInstallFamily") or "").strip()
    if family:
        return family
    # 1.0.7 及更早没有 Info.plist 系列标识，兼容读取其包内构建水印。
    try:
        text = (app / "Contents" / "Resources" / "engine" / "build_config.py").read_text(
            encoding="utf-8", errors="replace"
        )
        match = re.search(r'^BUILD_RELEASE_ID\s*=\s*["\']([^"\']+)', text, re.M)
        release_id = str(match.group(1) if match else "").lower()
        if release_id.startswith("eason-"):
            return FAMILY_PRIMARY
        if release_id.startswith("friend-"):
            return FAMILY_ALTERNATE
    except Exception:
        pass
    return ""


def bundle_id_allowed(app_path: Path | str, expected_family: str = "") -> bool:
    """常规启动限定当前 ID；安装/退出时显式指定家族并核对正式 ID 对。"""
    app = Path(app_path)
    actual = bundle_identifier(app)
    if expected_family:
        return (bundle_family(app) == expected_family
                and expected_family in FORMAL_BUNDLE_FAMILIES.get(actual, ()))
    if actual == APP_BUNDLE_ID:
        return True
    if actual not in LEGACY_BUNDLE_IDS:
        return False
    family = bundle_family(app)
    return bool(family and (not expected_family or family == expected_family))


def installed_bundle_allowed(app_path: Path | str) -> bool:
    """Recognize both formal installs, not authority to attach or replace."""
    app = Path(app_path)
    return (not app.is_symlink() and
            bundle_family(app) in FORMAL_BUNDLE_FAMILIES.get(bundle_identifier(app), ()))


def is_fengling_status(status_payload: Any) -> bool:
    if not isinstance(status_payload, dict) or status_payload.get("ok") is not True:
        return False
    if status_payload.get("appIdentity") == "fengling-studio":
        return True
    # 1.0.7 之前没有身份字段和 appVersion；至少要同时满足多项历史字段，
    # 后续结束进程前还会校验 UID、真实可执行路径和 Bundle ID。
    legacy_markers = {"token", "tokenSource", "receivedAt", "accountLabel", "defaultBrowser"}
    return len(legacy_markers.intersection(status_payload)) >= 2


def decide_port_owner(status_payload: Any, current_version: str) -> PortDecision:
    if not is_fengling_status(status_payload):
        return PortDecision("other", reason="status-not-fengling")
    owner_version = str(status_payload.get("appVersion") or "").strip()
    if not owner_version:
        return PortDecision("older", "", "1.0.6及更早")
    compared = compare_versions(owner_version, current_version)
    if compared < 0:
        return PortDecision("older", owner_version, owner_version)
    if compared == 0:
        return PortDecision("same", owner_version, owner_version)
    return PortDecision("newer", owner_version, owner_version)


def probe_status(port: int, timeout: float = 0.8) -> dict[str, Any]:
    try:
        with loopback_open(f"http://127.0.0.1:{int(port)}/api/status", timeout=timeout) as response:
            if response.status != 200:
                return {}
            data = json.loads(response.read().decode("utf-8", errors="replace") or "{}")
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def probe_runtime_identity(port: int, timeout: float = 0.8) -> dict[str, Any]:
    """查询监听进程在内存中的不透明构建指纹。

    指纹只用于区分“同版本的不同修补批次”，不含授权地址或分发名称。
    """
    try:
        with loopback_open(
            f"http://127.0.0.1:{int(port)}/api/runtime/identity", timeout=timeout
        ) as response:
            if response.status != 200:
                return {}
            data = json.loads(response.read().decode("utf-8", errors="replace") or "{}")
            if not isinstance(data, dict) or data.get("appIdentity") != "fengling-studio":
                return {}
            return data
    except Exception:
        return {}


def probe_job(port: int, timeout: float = 0.8) -> dict[str, Any]:
    try:
        with loopback_open(f"http://127.0.0.1:{int(port)}/api/job", timeout=timeout) as response:
            if response.status != 200:
                return {}
            data = json.loads(response.read().decode("utf-8", errors="replace") or "{}")
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def port_is_free(port: int) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", int(port)))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def choose_fallback_port(start: int = FALLBACK_PORT_START, end: int = FALLBACK_PORT_END) -> int:
    for port in range(int(start), int(end) + 1):
        if port_is_free(port):
            return port
    raise UpgradeError("本机没有可用端口，请退出其他风聆Studio窗口后重试。")


def _safe_json_file(path: Path) -> dict[str, Any]:
    try:
        flags = os.O_RDONLY | compat.O_NOFOLLOW
        fd = compat.os_open(path, flags)
        # Own the descriptor before metadata validation: every error must close it.
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            st = os.fstat(handle.fileno())
            if (not stat.S_ISREG(st.st_mode)
                    or not compat.owned_by_current_user(st)
                    or (not compat.IS_WINDOWS and (stat.S_IMODE(st.st_mode) & 0o077) != 0)):
                return {}
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def read_restart_marker(
    expected_version: str,
    expected_port: Optional[int],
    target_app: Path | str | None,
    marker_path: Path = UPDATER_MARKER,
    now: Optional[float] = None,
) -> dict[str, Any]:
    data = _safe_json_file(marker_path)
    if not data:
        return {}
    expires, port = data.get("expiresAt"), data.get("expectedPort")
    transaction_id = data.get("transactionId")
    # JSON accepts NaN/Infinity; the supported timestamp range also rejects
    # those and enormous integers before any conversion can raise.
    if (isinstance(expires, bool) or not isinstance(expires, (int, float))
            or not 0 < expires <= 253402300799
            or isinstance(port, bool) or not isinstance(port, int) or not 1024 <= port <= 65535
            or not isinstance(transaction_id, str)
            or not re.fullmatch(r"[0-9a-f]{32}", transaction_id)):
        return {}
    now_value = float(now if now is not None else time.time())
    if not math.isfinite(now_value) or expires < now_value:
        return {}
    if not isinstance(data.get("expectedVersion"), str) or data["expectedVersion"] != str(expected_version):
        return {}
    if expected_port is not None and port != expected_port:
        return {}
    if target_app:
        if (not isinstance(data.get("targetApp"), str) or not data["targetApp"]
                or not Path(data["targetApp"]).is_absolute()):
            return {}
        expected = os.path.normpath(str(Path(target_app).absolute()))
        actual = os.path.normpath(data["targetApp"])
        if actual != expected:
            return {}
        marker_family = data.get("expectedFamily", "")
        if not isinstance(marker_family, str):
            return {}
        if marker_family and bundle_family(Path(target_app)) != marker_family:
            return {}
    return data


def wait_for_port_release(port: int, timeout: float = 8.0) -> bool:
    deadline = time.time() + max(0.0, float(timeout))
    while time.time() < deadline:
        if port_is_free(port):
            return True
        time.sleep(0.2)
    return port_is_free(port)


def _runtime_record_for(port: int) -> dict[str, Any]:
    return _safe_json_file(RUNTIME_ROOT / f"instance-{int(port)}.json")


def request_graceful_shutdown(port: int, status_payload: dict[str, Any], timeout: float = 2.0,
                              *, interrupt_tasks: bool = False) -> str:
    record = _runtime_record_for(port)
    token = str(record.get("shutdownToken") or "")
    if not token:
        return "unsupported"
    expected_instance = str(status_payload.get("instanceId") or "")
    if expected_instance and str(record.get("instanceId") or "") != expected_instance:
        return "stale"
    payload = {"instanceId": expected_instance}
    if interrupt_tasks:
        payload["interruptTasksForInstall"] = True
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        f"http://127.0.0.1:{int(port)}/api/app/shutdown",
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Fengling-Shutdown-Token": token,
        },
    )
    try:
        with loopback_open(request, timeout=timeout) as response:
            return "accepted" if response.status == 202 else "rejected"
    except urllib.error.HTTPError as exc:
        with exc:
            if exc.code == 409:
                try:
                    data = json.loads(exc.read(4096))
                    if data.get("errorCode") == "UPDATE_BUSY":
                        return "updating"
                except Exception:
                    pass
                return "busy"
            if exc.code in {403, 404}:
                return "unsupported"
            return "rejected"
    except Exception:
        return "unsupported"


def _listening_pids(port: int) -> list[int]:
    proc = subprocess.run(
        ["/usr/sbin/lsof", "-nP", f"-iTCP:{int(port)}", "-sTCP:LISTEN", "-t"],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=3,
        check=False,
    )
    result: list[int] = []
    for line in proc.stdout.splitlines():
        try:
            pid = int(line.strip())
        except ValueError:
            continue
        if pid > 1 and pid not in result:
            result.append(pid)
    return result


def _proc_pidpath(pid: int) -> str:
    try:
        libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
        buffer = ctypes.create_string_buffer(4096)
        length = libproc.proc_pidpath(int(pid), buffer, ctypes.sizeof(buffer))
        return buffer.value.decode("utf-8", errors="replace") if length > 0 else ""
    except Exception:
        return ""


def _process_uid(pid: int) -> Optional[int]:
    proc = subprocess.run(
        ["/bin/ps", "-o", "uid=", "-p", str(int(pid))],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=3,
        check=False,
    )
    try:
        return int(proc.stdout.strip())
    except ValueError:
        return None


def _bundle_from_executable(executable_path: str) -> Optional[Path]:
    """提取最内层 App 路径；文件名不是身份，调用方仍须验证签名和 Bundle ID。"""
    raw = str(executable_path or "")
    executable = Path(raw)
    if not raw or not executable.is_absolute() or ".." in executable.parts:
        return None
    parts = executable.parts
    for index in range(len(parts) - 2, 0, -1):
        if parts[index].lower().endswith(".app") and parts[index + 1] == "Contents":
            bundle = Path(*parts[:index + 1])
            # 内核进程路径通常已解析链接；不接受人为提供的 App 符号链接别名。
            return None if bundle.is_symlink() else bundle
    return None


def validated_listener_pid(
    port: int,
    status_payload: dict[str, Any],
    expected_family: str = "",
) -> Optional[int]:
    pids = _listening_pids(port)
    if len(pids) != 1:
        return None
    pid = pids[0]
    advertised = int(status_payload.get("instancePid") or 0)
    if advertised and advertised != pid:
        return None
    if _process_uid(pid) != os.getuid():
        return None
    executable = _proc_pidpath(pid)
    bundle = _bundle_from_executable(executable)
    if bundle is None or not bundle_id_allowed(bundle, expected_family=expected_family):
        return None
    if expected_family and bundle_family(bundle) != expected_family:
        return None
    try:
        verify_official_app(bundle, bundle_version(bundle), allow_legacy=True)
    except Exception:
        return None
    # 身份校验完成后再确认一次监听关系，抵御核验期间 PID 变化。
    if _listening_pids(port) != [pid]:
        return None
    return pid


def listener_bundle_path(port: int, status_payload: dict[str, Any], expected_family: str = "") -> Optional[Path]:
    pid = validated_listener_pid(port, status_payload, expected_family=expected_family)
    if not pid:
        return None
    return _bundle_from_executable(_proc_pidpath(pid))


def stop_verified_legacy_process(
    port: int,
    status_payload: dict[str, Any],
    timeout: float = 8.0,
    expected_family: str = "",
) -> bool:
    # 确认框可能停留数秒；结束前必须重新读状态和任务接口，不能使用旧快照。
    latest = probe_status(port)
    if not is_fengling_status(latest):
        return False
    job = probe_job(port)
    if latest.get("job", {}).get("running") or job.get("running"):
        raise UpgradeError("老版本正在上传，不能强行关闭。请等待上传结束后再升级。")
    pid = validated_listener_pid(port, latest, expected_family=expected_family)
    if not pid:
        return False
    # 发 TERM 前再核对一次任务；把 TOCTOU 窗口压到最小。
    final_job = probe_job(port)
    if final_job.get("running"):
        raise UpgradeError("老版本刚刚开始上传，已取消关闭。请等待上传结束后再升级。")
    os.kill(pid, signal.SIGTERM)
    return wait_for_port_release(port, timeout=timeout)


def close_existing_instance(port: int, status_payload: dict[str, Any], expected_family: str = "",
                            *, interrupt_tasks: bool = False) -> bool:
    latest = probe_status(port)
    if interrupt_tasks:
        # Explicit manual installation is authority to stop jobs, not authority
        # to kill unknown listeners or interfere with a file-swap transaction.
        pid = validated_listener_pid(port, latest, expected_family=expected_family)
        if not pid:
            return False
        bundle = _bundle_from_executable(_proc_pidpath(pid))
        if not bundle:
            return False
        try:
            with loopback_open(f"http://127.0.0.1:{int(port)}/api/update/status", timeout=1) as response:
                updating = json.loads(response.read(16384))
            if updating.get("installing") or updating.get("downloading"):
                raise UpgradeError("另一次软件更新正在进行，请等它完成后再安装。")
        except UpgradeError:
            raise
        except Exception:
            pass  # Old/unresponsive releases are handled by verified processes.
        result = request_graceful_shutdown(port, latest, interrupt_tasks=True)
        if result == "updating":
            raise UpgradeError("另一次软件更新正在进行，请等它完成后再安装。")
        if result == "accepted":
            wait_for_port_release(port, timeout=8.0)
        # Also reap UI/conversion/upload children after the listener has exited.
        return stop_processes_for_bundle(bundle, force=True) and wait_for_port_release(port)
    if not is_fengling_status(latest):
        return False
    # 即使调用方暂时拿不到安装家族，也必须先证明监听者是当前
    # 用户的官方签名风聆 App，再发任何关机请求。
    if not validated_listener_pid(port, latest, expected_family=expected_family):
        return False
    if latest.get("job", {}).get("running") or probe_job(port).get("running"):
        raise UpgradeError("老版本正在上传，不能强行关闭。请等待上传结束后再升级。")
    result = request_graceful_shutdown(port, latest)
    if result == "busy":
        raise UpgradeError("老版本正在上传，不能强行关闭。请等待上传结束后再升级。")
    if result == "accepted" and wait_for_port_release(port, timeout=8.0):
        return True
    return stop_verified_legacy_process(port, latest, expected_family=expected_family)


def _run_ditto(source: Path, target: Path) -> None:
    proc = subprocess.run(
        ["/usr/bin/ditto", "--rsrc", "--extattr", "--noqtn", str(source), str(target)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=300,
        check=False,
    )
    if proc.returncode == 0:
        return
    if "No space left" in proc.stderr:
        raise InstallFailure("INSTALL_DISK_FULL", "磁盘空间不足，请清出空间后重新安装，无需重新下载。")
    if not any(text in proc.stderr for text in ("Permission denied", "Operation not permitted")):
        raise InstallFailure("INSTALL_COPY_FAILED", "安装包复制未完成，请检查磁盘是否可用，再重试安装。")
    # 标准账户通常没有直接写 /Applications 的权限；只在直接复制失败后，
    # 交给 macOS 自己弹管理员授权框，用户取消则保留明确错误。
    script = '''on run argv
set commandText to "/usr/bin/ditto --rsrc --extattr --noqtn " & quoted form of (item 1 of argv) & " " & quoted form of (item 2 of argv)
do shell script commandText with administrator privileges
end run'''
    elevated = subprocess.run(
        ["/usr/bin/osascript", "-e", script, str(source), str(target)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=300,
        check=False,
    )
    if elevated.returncode != 0:
        raise InstallFailure("INSTALL_PERMISSION", "没有获得安装权限。请重试，并在 macOS 系统弹窗中允许安装；不要把电脑密码发给客服。")


def move_to_trash(path: Path | str, trash_root: Path | str | None = None) -> None:
    target = Path(path)
    if not target.exists():
        return
    # 安装事务里的备份已经属于当前用户；先用同卷原子移动放进用户废纸篓。
    # Finder 对 /Applications 下的隐藏 .app 偶尔会拒绝，即使文件本身可写，
    # 旧实现随后就会错误弹出管理员授权并让安装页一直卡在“正在安装”。
    trash_dir = Path(trash_root) if trash_root is not None else Path.home() / ".Trash"
    trash_target = trash_dir / f"{target.stem}-旧版-{int(time.time())}-{os.getpid()}{target.suffix}"
    try:
        trash_dir.mkdir(parents=True, exist_ok=True)
        os.replace(target, trash_target)
        if not target.exists() and trash_target.exists():
            return
    except OSError:
        pass
    script = 'on run argv\ntell application "Finder" to delete POSIX file (item 1 of argv)\nend run'
    proc = subprocess.run(
        ["/usr/bin/osascript", "-e", script, str(target)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=60,
        check=False,
    )
    if proc.returncode == 0 and not target.exists():
        return
    # Finder 无法移动由管理员安装的 App 时，仍只“移动到当前用户废纸篓”，
    # 不执行 rm；管理员授权取消也不会破坏原 App。
    elevated_script = '''on run argv
set commandText to "/bin/mkdir -p " & quoted form of (item 2 of argv) & "; /bin/mv " & quoted form of (item 1 of argv) & " " & quoted form of (item 3 of argv)
do shell script commandText with administrator privileges
end run'''
    elevated = subprocess.run(
        [
            "/usr/bin/osascript", "-e", elevated_script,
            str(target), str(trash_target.parent), str(trash_target),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=120,
        check=False,
    )
    if elevated.returncode != 0 or target.exists():
        raise UpgradeError("旧版无法移入废纸篓，请退出正在运行的风聆Studio后重试。")


def open_app(path: Path | str) -> None:
    """Start the verified installed executable, not a cached LaunchServices copy.

    The caller still has to require the exact bundle's runtime/UI health. This
    does not clear quarantine or bypass Gatekeeper: assessment precedes exec.
    """
    target = Path(path).absolute()
    if target.is_symlink() or is_install_only_path(target):
        raise InstallFailure("INSTALL_OPEN_TARGET_INVALID", "安装目标位置异常，已停止打开，请复制排障信息联系客服。")
    version = bundle_version(target)
    verify_existing_app(target, version)
    name = str(read_bundle_info(target).get("CFBundleExecutable") or "")
    executable = target / "Contents" / "MacOS" / name
    if (not name or name in {".", ".."} or Path(name).name != name
            or not executable.is_file() or not os.access(executable, os.X_OK)
            or executable.is_symlink()
            or not executable.resolve().is_relative_to(target.resolve())):
        raise InstallFailure("INSTALL_EXECUTABLE_INVALID", "安装程序的启动文件不完整，请重新下载安装包。")
    env = os.environ.copy()
    # Do not inherit a development interpreter's import/runtime overrides.
    for key in ("PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP"):
        env.pop(key, None)
    try:
        proc = subprocess.Popen([str(executable)], cwd=str(target.parent), env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError as exc:
        raise InstallFailure("INSTALL_OPEN_FAILED", "安装完成，但启动文件未能打开，请复制安装排障信息联系客服。") from exc
    with _launch_lock:
        _launched_apps[str(target.resolve())] = (proc, version, time.monotonic())
    threading.Thread(target=proc.wait, daemon=True, name="installed-app-reaper").start()


def check_install_quarantine(path: Path, *, prepare_verified_copy: bool = False) -> None:
    """Fail before swapping if an installation copy still carries quarantine.

    Source and destination signatures are verified by the caller. Never remove
    attributes from the downloaded source or disable system-wide protection.
    """
    if platform.system() == "Darwin":
        try:
            result = subprocess.run(["/usr/bin/xattr", str(path)], capture_output=True,
                                    text=True, timeout=10, check=True)
            attributes = result.stdout.splitlines()
        except (OSError, subprocess.SubprocessError) as exc:
            raise InstallFailure("INSTALL_ATTRIBUTE_CHECK_FAILED",
                "无法检查新版的安装属性，原版尚未替换。请复制安装排障信息联系客服。") from exc
        if "com.apple.quarantine" in attributes:
            if prepare_verified_copy and not path.is_symlink() and re.fullmatch(
                    r"\.风聆Studio\.install-[0-9a-f]{12}\.app", path.name):
                try:
                    subprocess.run(["/usr/bin/xattr", "-d", "com.apple.quarantine", str(path)],
                                   capture_output=True, text=True, timeout=10, check=True)
                except (OSError, subprocess.SubprocessError) as exc:
                    raise InstallFailure("INSTALL_QUARANTINE_PERMISSION",
                        "macOS 未允许完成安装属性设置，原版尚未替换。请在系统设置的隐私与安全性中检查 App 管理权限，并复制安装排障信息联系客服。") from exc
                return check_install_quarantine(path)
            raise InstallFailure("INSTALL_QUARANTINE_PENDING",
                "macOS 仍将安装副本标记为下载文件，本次已停止替换以避免反复打开安装页。请复制安装排障信息联系客服。")


def verify_official_app(path: Path, expected_version: str, allow_legacy: bool = False) -> dict[str, Any]:
    """复用自动更新的同一套官方签名、团队、架构和 Gatekeeper 校验。"""
    try:
        import auto_updater  # type: ignore  # 打包后 engine 目录会直接进 sys.path
    except ModuleNotFoundError:
        from . import auto_updater  # type: ignore  # 源码包形式运行/测试
    actual_bundle_id = bundle_identifier(path)
    if actual_bundle_id != APP_BUNDLE_ID:
        if not allow_legacy or not installed_bundle_allowed(path):
            raise UpgradeError("软件身份不匹配，已停止操作。")
    if not installed_bundle_allowed(path):
        raise UpgradeError("软件身份不匹配，已停止操作。")
    return auto_updater.verify_update_app(
        path,
        expected_version=expected_version,
        expected_arch=platform.machine().lower(),
        expected_bundle_id=actual_bundle_id,
        verify_signature=True,
    )


def verify_existing_app(path: Path, version: str):
    """Installed/rollback targets may be either known formal series."""
    return verify_official_app(path, version, allow_legacy=True)


def launch_installed_copy_if_ready(
    source_app: Path | str,
    source_version: str,
    target_app: Path | str,
    *,
    verify_func: Callable[[Path, str], Any] = verify_official_app,
    open_func: Callable[[Path], None] = open_app,
    health_func: Optional[Callable[[Path, str, str], bool]] = None,
) -> bool:
    """从 DMG 误点时，把客户直接送到已经装好的正式副本。

    只接受同一安装家族、同一正式 bundle id 且版本不旧于当前 DMG 的
    /Applications 副本；同版本的构建指纹也必须一致。任何身份、签名或版本
    判断不确定时都返回 False，继续走原有安装页；绝不跨分发系列静默切换。
    """
    source = Path(source_app)
    target = Path(target_app)
    try:
        if not source.is_dir() or not target.is_dir():
            return False
        if bundle_identifier(source) != APP_BUNDLE_ID or bundle_identifier(target) != APP_BUNDLE_ID:
            return False
        actual_source_version = bundle_version(source)
        target_version = bundle_version(target)
        source_family = bundle_family(source)
        target_family = bundle_family(target)
        if (
            not actual_source_version
            or actual_source_version != str(source_version or "")
            or not target_version
            or not source_family
            or target_family != source_family
            or compare_versions(target_version, actual_source_version) < 0
        ):
            return False
        with installation_lock(target, timeout=.2):
            # 不在未完成的文件交换中间打开另一份副本。
            if installation_record_path(target).exists():
                return False
            verify_func(source, actual_source_version)
            verify_func(target, target_version)
            if compare_versions(target_version, actual_source_version) == 0:
                source_fingerprint = str(read_bundle_info(source).get("FenglingRuntimeFingerprint") or "").strip()
                target_fingerprint = str(read_bundle_info(target).get("FenglingRuntimeFingerprint") or "").strip()
                # A same-version repair build still needs explicit installation.
                # Preserve legacy redirection only when both predate fingerprints.
                if source_fingerprint != target_fingerprint:
                    return False
            # An existing quarantined copy can launch another translocated
            # installer. Offer one explicit reinstall instead of recursive open.
            check_install_quarantine(target)
            open_func(target)
            if health_func is None:
                health_func = lambda app, version, family: installed_app_healthy(
                    app, version, family,
                    port=int(read_bundle_info(app).get("FenglingRuntimePort") or DEFAULT_PORT),
                    timeout=30.0,
                )
            return bool(health_func(target, target_version, target_family))
    except Exception:
        # 自动转跳只是减少安装误区的便利路径；失败时回到可见安装页，
        # 不能因转跳检查异常让客户连安装入口都看不到。
        return False


def _move_path(source: Path, target: Path) -> None:
    try:
        os.replace(source, target)
        return
    except OSError:
        pass
    script = '''on run argv
set commandText to "/bin/mv " & quoted form of (item 1 of argv) & " " & quoted form of (item 2 of argv)
do shell script commandText with administrator privileges
end run'''
    proc = subprocess.run(
        ["/usr/bin/osascript", "-e", script, str(source), str(target)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=120,
        check=False,
    )
    if proc.returncode != 0 or source.exists() or not target.exists():
        raise UpgradeError("没有获得替换权限，现有版本保持不变。")


def _same_path(left: Path, right: Path) -> bool:
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return os.path.normcase(os.path.normpath(str(left))) == os.path.normcase(os.path.normpath(str(right)))


def running_install_copies(source_app: Path, current_version: str, *,
                          allowed_families: Iterable[str] = (),
                          verify_func=None) -> list[AppCopy]:
    """Discover running official copies, independently of file-cleanup rules.

    DMG/translocated copies may be stopped, never moved or deleted. Current
    installer, newer builds, development trees and other users are excluded.
    Signatures are checked here and again immediately before termination.
    """
    source = Path(source_app).absolute()
    families = {bundle_family(source), *allowed_families} - {""}
    snapshot = subprocess.run(["/bin/ps", "-axo", "pid="], text=True,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5, check=True)
    copies, seen = [], set()
    for raw in snapshot.stdout.splitlines():
        if not raw.strip().isdigit():
            continue
        pid = int(raw)
        if pid in {os.getpid(), os.getppid()} or _process_uid(pid) != os.getuid():
            continue
        path = _bundle_from_executable(_proc_pidpath(pid))
        if not path or path in seen:
            continue
        seen.add(path)
        if (_same_path(path, source) or path.is_symlink()
                or (not is_install_only_path(path) and not _safe_cleanup_path(path))):
            continue
        family, version = bundle_family(path), bundle_version(path)
        if (family not in families or not version or not installed_bundle_allowed(path)
                or compare_versions(version, current_version) > 0):
            continue
        try:
            (verify_func or verify_existing_app)(path, version)
        except Exception:
            continue
        copies.append(AppCopy(path, version, _display_path(path)))
    return copies


def stop_processes_for_bundle(
    app_path: Path,
    timeout: float = 6.0,
    *,
    verify_func: Optional[Callable[[Path, str], Any]] = None,
    force: bool = False,
) -> bool:
    """验证官方 App 后，只结束其中属于当前用户的进程，允许客户改过 App 名称。"""
    app_path = Path(app_path).absolute()
    version = bundle_version(app_path)
    if (
        app_path.is_symlink()
        or not app_path.is_dir()
        or not version
        or not bundle_family(app_path)
        or not installed_bundle_allowed(app_path)
    ):
        return False
    try:
        if verify_func is None:
            verify_official_app(app_path, version, allow_legacy=True)
        else:
            verify_func(app_path, version)
    except Exception:
        return False
    proc = subprocess.run(
        ["/bin/ps", "-axo", "pid="], text=True, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, timeout=5, check=False,
    )
    trusted: list[int] = []
    birth: dict[int, str] = {}
    executables: dict[int, str] = {}
    def start_stamp(pid: int) -> str:
        result = subprocess.run(
            ["/bin/ps", "-o", "lstart=", "-p", str(pid)], text=True,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=3, check=False,
        )
        return result.stdout.strip()
    for raw in proc.stdout.splitlines():
        try:
            pid = int(raw.strip())
        except ValueError:
            continue
        if pid in {os.getpid(), os.getppid()} or _process_uid(pid) != os.getuid():
            continue
        bundle = _bundle_from_executable(_proc_pidpath(pid))
        if bundle and _same_path(bundle, app_path):
            if force:
                birth[pid] = start_stamp(pid)
                executables[pid] = _proc_pidpath(pid)
                if not birth[pid]:
                    return False  # Cannot safely track this process through escalation.
            trusted.append(pid)
    if force:
        # Older releases can spawn system Python/ffmpeg outside their App.
        # Capture their OS parent relationship BEFORE stopping the parent;
        # do not infer ownership from process names or a shared process group.
        snapshot = subprocess.run(["/bin/ps", "-axo", "pid=,ppid="], text=True,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5, check=False)
        parents = {}
        for row in snapshot.stdout.splitlines():
            fields = row.split()
            if len(fields) == 2 and all(value.isdigit() for value in fields):
                parents[int(fields[0])] = int(fields[1])
        while True:
            added = []
            for pid, parent in parents.items():
                if pid in trusted or parent not in trusted or pid in {os.getpid(), os.getppid()}:
                    continue
                if _process_uid(pid) != os.getuid():
                    continue
                current_parent = subprocess.run(["/bin/ps", "-o", "ppid=", "-p", str(pid)],
                    text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=3, check=False)
                if (current_parent.stdout.strip() != str(parent)
                        or start_stamp(parent) != birth[parent]
                        or _proc_pidpath(parent) != executables[parent]):
                    continue
                stamp, executable = start_stamp(pid), _proc_pidpath(pid)
                if stamp and executable:
                    birth[pid], executables[pid] = stamp, executable
                    added.append(pid)
            if not added:
                break
            trusted.extend(added)
        trusted.reverse()  # Stop children first to reduce orphan/respawn windows.
    def same_process(pid: int) -> bool:
        return bool(_process_uid(pid) == os.getuid()
                    and _proc_pidpath(pid) == executables.get(pid)
                    and start_stamp(pid) == birth.get(pid))
    def bundle_is_quiet() -> bool:
        # If an external launcher respawned a different instance, do not claim
        # success or replace its files. A later explicit retry can re-identify it.
        snapshot = subprocess.run(["/bin/ps", "-axo", "pid="], text=True,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5, check=False)
        for raw in snapshot.stdout.splitlines():
            if not raw.strip().isdigit():
                continue
            pid = int(raw)
            if pid in {os.getpid(), os.getppid()} or _process_uid(pid) != os.getuid():
                continue
            bundle = _bundle_from_executable(_proc_pidpath(pid))
            if bundle and _same_path(bundle, app_path):
                return False
        return True
    signaled: list[int] = []
    for pid in trusted:
        # 扫描期间进程可能退出、PID 可能复用；发送信号前重新核对所有权和真实路径。
        bundle = _bundle_from_executable(_proc_pidpath(pid))
        if force and not same_process(pid):
            if _proc_pidpath(pid):
                return False  # PID/executable changed: do not kill or replace.
            continue
        if not force and (_process_uid(pid) != os.getuid() or not bundle or not _same_path(bundle, app_path)):
            continue
        try:
            os.kill(pid, signal.SIGTERM)
            signaled.append(pid)
        except ProcessLookupError:
            pass
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        alive = []
        for pid in signaled:
            try:
                os.kill(pid, 0)
                alive.append(pid)
            except ProcessLookupError:
                continue
        if not alive:
            return bundle_is_quiet() if force else True
        time.sleep(0.2)
    if not force:
        return not signaled
    try:
        if verify_func is None:
            verify_official_app(app_path, version, allow_legacy=True)
        else:
            verify_func(app_path, version)
    except Exception:
        return False
    # Escalation is used only by explicit installation. Recheck every PID's
    # owner and kernel executable path; never kill a process group by name.
    for pid in signaled:
        if same_process(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    deadline = time.monotonic() + max(1.0, timeout)
    while time.monotonic() < deadline:
        remaining = [pid for pid in signaled if same_process(pid)]
        if not remaining:
            return bundle_is_quiet()
        time.sleep(0.1)
    return False


def installed_app_healthy(
    target: Path,
    expected_version: str,
    expected_family: str,
    port: int = DEFAULT_PORT,
    timeout: float = 120.0,
) -> bool:
    # 新下载的 App 首次打开时，macOS 可能等待用户确认“打开”。不能用短超时
    # 把正常的人机确认误判成启动失败并回滚到旧版。
    deadline = time.monotonic() + timeout
    target_info = read_bundle_info(target)
    expected_fingerprint = str(target_info.get("FenglingRuntimeFingerprint") or "")
    target_port = port
    try:
        configured_port = target_info.get("FenglingRuntimePort")
        parsed_port = int(configured_port)
        if not isinstance(configured_port, bool) and 1024 <= parsed_port <= 65535:
            target_port = parsed_port
    except (TypeError, ValueError, OverflowError):
        pass
    # Rollback can restore the other formal family. Its actual bundle port,
    # not the installer's port, must be checked before compatible fallbacks.
    candidates = list(dict.fromkeys([target_port, port, *range(FALLBACK_PORT_START, FALLBACK_PORT_END + 1)]))
    launch_key = str(target.resolve())
    while time.monotonic() < deadline:
        # Readiness must not depend on token/browser/license checks in status.
        for candidate in candidates:
            if time.monotonic() >= deadline:
                break
            if port_is_free(candidate):
                continue
            status = probe_runtime_identity(candidate, timeout=0.3)
            if (
                str(status.get("appVersion") or "") == expected_version
                and status.get("appIdentity") == "fengling-studio"
                and status.get("engineProtocol") == 2
                and (not expected_fingerprint or status.get("runtimeBuildFingerprint") == expected_fingerprint)
                and (compare_versions(expected_version, "2.1.0") < 0 or status.get("nativeUiReady") is True)
            ):
                pid = validated_listener_pid(candidate, status, expected_family=expected_family)
                if pid:
                    bundle = _bundle_from_executable(_proc_pidpath(pid))
                    if bundle and _same_path(bundle, target):
                        with _launch_lock:
                            _launched_apps.pop(launch_key, None)
                        return True
        # A successful handoff can exit the launcher; therefore first check the
        # exact runtime above. An exited child without a ready runtime must not
        # leave the customer waiting for the entire 120-second budget.
        with _launch_lock:
            launched = _launched_apps.get(launch_key)
            if (launched and launched[1] == expected_version
                    and time.monotonic() - launched[2] >= 2.0
                    and launched[0].poll() is not None):
                _launched_apps.pop(launch_key, None)
                return False
        time.sleep(0.2)
    with _launch_lock:
        _launched_apps.pop(launch_key, None)
    return False


def recover_installation(
    target: Path, *, verify_func=verify_official_app, open_func=open_app,
    health_func=installed_app_healthy, move_func=_move_path, trash_func=move_to_trash,
    recheck_new: bool = True,
) -> str:
    """在目标级锁内恢复。记录不是授权，所有旧/新 App 都重新核验签名与身份。"""
    path = installation_record_path(target)
    if not path.exists():
        return ""
    record = _safe_json_file(path)
    nonce = str(record.get("nonce") or "")
    if (record.get("schema") != 1 or not re.fullmatch(r"[0-9a-f]{12}", nonce)
            or record.get("phase") not in {"preparing", "prepared", "swapping", "opening", "healthy", "restored", "recovery"}):
        raise InstallFailure("INSTALL_STATE_UNSAFE", "上次安装记录无法确认，请复制安装排障信息联系客服。")
    backup = target.parent / f".{target.stem}.backup-{nonce}{target.suffix}"
    temporary = target.parent / f".{target.stem}.install-{nonce}{target.suffix}"
    if any(item.is_symlink() for item in (target, backup, temporary)):
        raise InstallFailure("INSTALL_STATE_UNSAFE", "安装恢复位置异常，已保留现有文件，请联系客服。")
    def verify(path, prefix):
        version, family = record.get(prefix + "Version"), record.get(prefix + "Family")
        if (not version or not family or bundle_version(path) != version
                or bundle_family(path) != family or not bundle_id_allowed(path, expected_family=family)):
            raise InstallFailure("INSTALL_STATE_UNSAFE", "上次安装文件已发生变化，已停止恢复以保护文件。")
        if verify_func is verify_official_app:
            verify_existing_app(path, version)
        else:
            verify_func(path, version)
    if record["phase"] == "preparing" and not backup.exists():
        # Copying may have been interrupted before a complete signed staging
        # bundle existed. No swap began. Preserve the partial copy and journal,
        # verify the untouched old target (if present), then allow a new attempt.
        if target.exists():
            verify(target, "old")
        os.replace(path, path.with_name(path.name + ".recovered-" + uuid.uuid4().hex))
        return "preparation-abandoned"
    # No cleanup of a journal-named staged bundle before checking its identity.
    # A record is not authority to delete arbitrary files at that pathname.
    if temporary.exists():
        verify(temporary, "new")
    if backup.exists():
        verify(backup, "old")
        if target.exists():
            verify(target, "new")
            if record["phase"] == "healthy" or (recheck_new and health_func(target, record["newVersion"], record["newFamily"])):
                trash_func(backup)
                if temporary.exists():
                    trash_func(temporary)
                path.unlink(missing_ok=True)
                return "installed"
            # Recovery can be resumed by either official channel's installer.
            # Use the same installed-bundle trust policy as verify() above;
            # source-package checks and process ownership checks stay strict.
            process_verifier = verify_existing_app if verify_func is verify_official_app else verify_func
            if not stop_processes_for_bundle(target, verify_func=process_verifier, force=True):
                raise InstallFailure("INSTALL_RECOVERY_PENDING", "新版未能正常启动，恢复尚未完成。旧版备份已保留，请稍后重新打开安装包继续恢复。")
            trash_func(target)
        move_func(backup, target)
        verify(target, "old")
        record["phase"] = "restored"
        _save_install_record(target, record)
        open_func(target)
        ready = health_func(target, record["oldVersion"], record["oldFamily"])
        if temporary.exists():
            trash_func(temporary)
        path.unlink(missing_ok=True)
        return "restored" if ready else "restored-not-started"
    if target.exists():
        old = bundle_version(target) == record.get("oldVersion") and bundle_family(target) == record.get("oldFamily")
        verify(target, "old" if old else "new")
    elif record.get("oldVersion"):
        # The target AND backup are absent: there is nothing to overwrite or
        # restore. Retire only the validated journal, preserving staged files.
        # The next explicit install verifies/copies its own source from scratch.
        archive = path.with_name(path.name + ".recovered-" + uuid.uuid4().hex)
        os.replace(path, archive)
        # Keep any verified staged copy for support/recovery, not customer data.
        return "missing-target-retry"
    if temporary.exists():
        trash_func(temporary)
    path.unlink(missing_ok=True)
    return "unchanged"


def cleanup_stale_install_artifacts(
    target: Path, *, verify_func=verify_existing_app, trash_func=move_to_trash,
    now: Optional[float] = None, max_age_seconds: float = 7 * 86400,
) -> dict[str, int]:
    """Retire only old, user-owned, verified staging copies and stale journals."""
    target = Path(target).absolute()
    current = float(time.time() if now is None else now)
    cutoff = current - max(86400.0, float(max_age_seconds))
    record_path = installation_record_path(target)
    active = _safe_json_file(record_path) if record_path.exists() else {}
    active_nonce = str(active.get("nonce") or "")
    moved = archived = 0
    pattern = re.compile(rf"\.{re.escape(target.stem)}\.install-([0-9a-f]{{12}}){re.escape(target.suffix)}")
    try:
        candidates = list(target.parent.iterdir())
    except OSError:
        candidates = []
    for candidate in candidates:
        match = pattern.fullmatch(candidate.name)
        if not match or match.group(1) == active_nonce:
            continue
        try:
            info = candidate.lstat()
            if (candidate.is_symlink() or not candidate.is_dir()
                    or info.st_uid != os.getuid() or info.st_mtime >= cutoff):
                continue
            version = bundle_version(candidate)
            family = bundle_family(candidate)
            if not version or not family or not bundle_id_allowed(candidate, expected_family=family):
                continue
            verify_func(candidate, version)
            trash_func(candidate)
            moved += 1
        except Exception:
            continue
    archive_pattern = re.compile(re.escape(record_path.name) + r"\.recovered-[0-9a-f]{32}")
    try:
        journals = list(record_path.parent.iterdir())
    except OSError:
        journals = []
    for journal in journals:
        if not archive_pattern.fullmatch(journal.name):
            continue
        try:
            info = journal.lstat()
            if (journal.is_symlink() or not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.getuid() or (stat.S_IMODE(info.st_mode) & 0o077)
                    or info.st_mtime >= cutoff):
                continue
            journal.unlink()
            archived += 1
        except OSError:
            continue
    return {"stagedMoved": moved, "journalsRemoved": archived}


def install_app(
    source_app: Path | str,
    target_app: Path | str,
    *,
    trash_func: Callable[[Path], None] = move_to_trash,
    copy_func: Callable[[Path, Path], None] = _run_ditto,
    open_func: Callable[[Path], None] = open_app,
    move_func: Callable[[Path, Path], None] = _move_path,
    verify_func: Callable[[Path, str], Any] = verify_official_app,
    health_func: Callable[[Path, str, str], bool] = installed_app_healthy,
    replace_family: str = "",
    before_swap: Optional[Callable[[], None]] = None,
    progress: Optional[Callable[[str], None]] = None,
) -> dict[str, Any]:
    source, target = Path(source_app), Path(target_app)
    source_info = read_bundle_info(source)
    if str(source_info.get("CFBundleIdentifier") or "") != APP_BUNDLE_ID:
        raise UpgradeError("当前安装包身份校验失败，请重新下载官方安装包。")
    source_version = bundle_version(source)
    if not source_version:
        raise UpgradeError("当前安装包缺少版本信息，请重新下载。")
    source_family = bundle_family(source)
    if not source_family:
        raise UpgradeError("当前安装包缺少完整身份信息，请重新下载官方安装包。")
    try:
        verify_func(source, source_version)
    except UpgradeError:
        raise
    except Exception as exc:
        raise UpgradeError(f"当前安装包未通过苹果安全校验：{exc}") from exc
    install_preflight(source, target)
    target.parent.mkdir(parents=True, exist_ok=True)
    cleanup_stale_install_artifacts(target, verify_func=verify_func, trash_func=trash_func)
    if target.exists():
        target_version = bundle_version(target)
        if not installed_bundle_allowed(target):
            raise UpgradeError("‘应用程序’中已有一个无法确认的同名软件。为保护现有文件，本次未覆盖。")
        target_family = bundle_family(target)
        known_families = {FAMILY_PRIMARY, FAMILY_ALTERNATE}
        family_switch_allowed = bool(
            replace_family
            and target_family == replace_family
            and source_family != target_family
            and source_family in known_families
            and target_family in known_families
        )
        if not target_family or (source_family != target_family and not family_switch_allowed):
            raise UpgradeError("‘应用程序’中已有一个无法确认的同名软件。为保护现有文件，本次未覆盖。")
        if family_switch_allowed:
            if not target_version:
                raise UpgradeError("原安装缺少版本信息，无法安全切换。")
            try:
                if verify_func is verify_official_app:
                    verify_existing_app(target, target_version)
                else:
                    verify_func(target, target_version)
            except UpgradeError:
                raise
            except Exception as exc:
                raise UpgradeError(f"原安装未通过苹果安全校验：{exc}") from exc
        if target_version and compare_versions(target_version, source_version) > 0:
            if family_switch_allowed:
                raise UpgradeError("本次安装包版本较旧，请获取同版本或更新版本后再切换。")
            if verify_func is verify_official_app:
                verify_existing_app(target, target_version)
            else:
                verify_func(target, target_version)
            if progress:
                progress("opening")
            open_func(target)
            if not health_func(target, target_version, target_family or source_family):
                raise UpgradeError("已安装的更新版本没有正常启动，请从‘应用程序’手动打开。")
            if progress:
                progress("healthy")
            return {"installed": False, "openedNewer": True, "version": target_version}

    nonce = uuid.uuid4().hex[:12]
    temporary = target.parent / f".{target.stem}.install-{nonce}{target.suffix}"
    backup = target.parent / f".{target.stem}.backup-{nonce}{target.suffix}"
    had_target = target.exists()
    record = {"schema": 1, "nonce": nonce, "phase": "preparing",
              "oldVersion": bundle_version(target), "oldFamily": bundle_family(target),
              "newVersion": source_version, "newFamily": source_family}
    def stage(phase: str):
        record["phase"] = phase
        _save_install_record(target, record)
        if progress:
            progress(phase)
    stage("preparing")
    try:
        copy_func(source, temporary)
        if bundle_identifier(temporary) != APP_BUNDLE_ID or bundle_version(temporary) != source_version:
            raise UpgradeError("复制后的软件身份校验失败，现有版本保持不变。")
        if bundle_family(temporary) != source_family:
            raise UpgradeError("复制后的软件身份不一致，现有版本保持不变。")
        verify_func(temporary, source_version)
        check_install_quarantine(temporary, prepare_verified_copy=True)
        stage("prepared")
        # 复制和签名全部通过后，才中断旧任务。回调失败时旧文件不交换。
        if before_swap:
            before_swap()
        if had_target != target.exists() or (had_target and (
                bundle_version(target) != record["oldVersion"] or bundle_family(target) != record["oldFamily"])):
            raise InstallFailure("INSTALL_TARGET_CHANGED", "安装期间现有版本发生变化，已停止覆盖，请重试。")
        stage("swapping")
        if had_target:
            move_func(target, backup)
        move_func(temporary, target)
        stage("opening")
        open_func(target)
        if not health_func(target, source_version, source_family):
            raise InstallFailure("INSTALL_STARTUP_FAILED", "新版没有通过启动自检。")
        stage("healthy")
    except Exception as exc:
        try:
            if progress:
                try:
                    progress("rolling_back")
                except Exception:
                    pass  # A display failure must never prevent restoration.
            restored = recover_installation(target, verify_func=verify_func, open_func=open_func,
                health_func=health_func, move_func=move_func, trash_func=trash_func, recheck_new=False)
        except Exception as recovery_error:
            raise InstallFailure("INSTALL_RECOVERY_PENDING", "安装未完成，自动恢复也尚未完成。现有文件和原版备份已保留，请重新打开安装包继续恢复，或复制排障信息联系客服。") from recovery_error
        if restored in {"restored", "restored-not-started"}:
            suffix = "并已通过启动检查。" if restored == "restored" else "文件，但尚未确认正常打开。请重新打开安装包再试。"
            raise InstallFailure("INSTALL_ROLLED_BACK" if restored == "restored" else "INSTALL_ROLLBACK_STARTUP_FAILED",
                "新版没有通过安装检查，已恢复原版本" + suffix) from exc
        if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
            raise InstallFailure("INSTALL_DISK_FULL", "磁盘空间不足，请清出空间后重试安装，无需重新下载。") from exc
        if isinstance(exc, PermissionError):
            raise InstallFailure("INSTALL_PERMISSION", "没有获得安装权限，请重试并允许 macOS 系统授权。") from exc
        raise
    # 安装成功后的备份清理失败不能把正常新版回滚。
    cleanup_pending = False
    try:
        if backup.exists():
            trash_func(backup)
        installation_record_path(target).unlink(missing_ok=True)
    except Exception:
        cleanup_pending = True
    return {"installed": True, "openedNewer": False, "version": source_version, "cleanupPending": cleanup_pending}


def _display_path(path: Path) -> str:
    home = Path.home()
    try:
        rel = path.relative_to(home)
        aliases = {"Desktop": "桌面", "Downloads": "下载", "Applications": "应用程序"}
        parts = list(rel.parts)
        if parts:
            parts[0] = aliases.get(parts[0], parts[0])
        return "/".join(parts)
    except ValueError:
        return str(path)


def _safe_cleanup_path(path: Path, *, app_bundle: bool = True) -> bool:
    """Apply the same fail-closed boundary to every copy-discovery source.

    A signature proves who made an App, not permission to move a developer's
    build or backup. Do not resolve away hidden/symlink parents before checking
    them: custom roots and injected Spotlight results must not bypass this gate.
    """
    candidate = path.expanduser().absolute()
    protected_parts = {
        "01_启动入口", "01_启动入口 app", "02_素材库", "03_源代码与工具",
        "04_音源与歌词暂存", "05_正式客户分发包", "90_弃用归档", "99_归档",
        "_worktrees", "worktrees", "_source_backups", "source_backups",
        "archive", "archives", "backup", "backups", "node_modules",
        "deriveddata", "build", "dist", "venv", "apptranslocation",
    }
    if app_bundle and candidate.suffix.lower() != ".app":
        return False
    if str(candidate).startswith("/Volumes/") or candidate == Path("/Volumes"):
        return False
    if any(
        part.startswith(".")
        or part.casefold() in protected_parts
        or part.casefold().startswith("_build-")
        for part in candidate.parts
    ):
        return False
    try:
        for item in (candidate, *candidate.parents):
            try:
                if stat.S_ISLNK(item.lstat().st_mode):
                    return False
            except FileNotFoundError:
                continue  # Spotlight may still contain stale metadata.
        # A .git file identifies a worktree just as a .git directory identifies
        # a checkout. Test metadata only; never inspect repository contents.
        for parent in candidate.parents:
            for marker_name in (".git", ".hg", ".svn"):
                try:
                    (parent / marker_name).lstat()
                except FileNotFoundError:
                    continue
                return False
    except OSError:
        return False
    return True


def _iter_apps(root: Path) -> Iterable[Path]:
    if not _safe_cleanup_path(root, app_bundle=False):
        return
    if not root.exists():
        return
    if root.suffix.lower() == ".app" and not root.is_symlink():
        yield root
        return
    try:
        for child in root.iterdir():
            if child.suffix.lower() == ".app" and child.is_dir() and not child.is_symlink():
                yield child
            elif (
                child.is_dir()
                and root == Path.home() / "Downloads"
                and _safe_cleanup_path(child, app_bundle=False)
            ):
                # 下载目录只下探一层，避免全盘扫描和误触隐私目录。
                for nested in child.iterdir():
                    if nested.suffix.lower() == ".app" and nested.is_dir() and not nested.is_symlink():
                        yield nested
    except (OSError, PermissionError):
        return


def spotlight_app_candidates(bundle_ids: Optional[Iterable[str]] = None) -> list[Path]:
    """Use Spotlight to find local copies outside the three obvious folders.

    ``mdfind`` only returns metadata matches; every result still has to pass the
    install-family, bundle-id and Developer ID checks in ``scan_older_copies``.
    Mounted DMGs, Trash, build output and App Translocation are intentionally
    excluded so the cleanup prompt cannot offer disposable or developer assets.
    """
    ids = [str(item or "").strip() for item in (bundle_ids or {APP_BUNDLE_ID, *LEGACY_BUNDLE_IDS})]
    ids = sorted({item for item in ids if item})
    found: list[Path] = []
    seen: set[str] = set()
    for bundle_id in ids:
        try:
            proc = subprocess.run(
                ["/usr/bin/mdfind", f'kMDItemCFBundleIdentifier == "{bundle_id}"c'],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=8,
                check=False,
            )
        except Exception:
            continue
        for raw in proc.stdout.splitlines():
            candidate = Path(raw.strip()).expanduser().absolute()
            text = str(candidate)
            if not raw.strip() or not _safe_cleanup_path(candidate):
                continue
            # Only local user data and /Applications are in scope. Network mounts,
            # system snapshots and other users' homes are never offered for cleanup.
            try:
                in_home = candidate.is_relative_to(Path.home())
            except AttributeError:  # Python 3.8 compatibility for source tooling.
                try:
                    candidate.relative_to(Path.home())
                    in_home = True
                except ValueError:
                    in_home = False
            if not in_home and not text.startswith("/Applications/"):
                continue
            key = os.path.normcase(os.path.normpath(text))
            if key in seen:
                continue
            seen.add(key)
            found.append(candidate)
    return found


def scan_older_copies(
    current_app: Path | str,
    current_version: str,
    roots: Optional[Iterable[Path | str]] = None,
    verify_func: Callable[[Path, str], Any] = verify_existing_app,
    spotlight_func: Optional[Callable[[], Iterable[Path | str]]] = None,
) -> list[AppCopy]:
    current = Path(current_app).absolute()
    current_family = bundle_family(current)
    if not current_family:
        return []  # 无系列标识时宁可不清理，也不跨分发版本误删。
    include_spotlight = roots is None
    roots = roots or (Path("/Applications"), Path.home() / "Desktop", Path.home() / "Downloads")
    result: list[AppCopy] = []
    seen: set[str] = set()
    candidates: list[Path] = []
    for root in roots:
        candidates.extend(_iter_apps(Path(root)))
    if spotlight_func is not None:
        try:
            candidates.extend(Path(item) for item in spotlight_func())
        except Exception:
            pass
    elif include_spotlight:
        candidates.extend(spotlight_app_candidates())
    for candidate in candidates:
        # 自安装事务会在 /Applications 下短暂生成
        # .风聆Studio.install-* / .风聆Studio.backup-*。它们不是用户留下
        # 的旧副本，也不能在事务尚未提交时交给“旧版本清理”处理。
        if not _safe_cleanup_path(candidate) or not candidate.is_dir():
            continue
        absolute = candidate.absolute()
        key = os.path.normcase(os.path.normpath(str(absolute)))
        if key in seen or key == os.path.normcase(os.path.normpath(str(current))):
            continue
        seen.add(key)
        if not bundle_id_allowed(absolute, expected_family=current_family):
            continue
        if bundle_family(absolute) != current_family:
            continue
        version = bundle_version(absolute)
        if version and compare_versions(version, current_version) <= 0:
            try:
                verify_func(absolute, version)
            except Exception:
                continue
            result.append(AppCopy(absolute, version, _display_path(absolute)))
    return sorted(result, key=lambda item: (version_key(item.version), item.display_path))


def scan_alternate_family_copies(
    current_app: Path | str,
    known_families: Iterable[str],
    roots: Optional[Iterable[Path | str]] = None,
    verify_func: Callable[[Path, str], Any] = verify_existing_app,
    spotlight_func: Optional[Callable[[], Iterable[Path | str]]] = None,
) -> list[AppCopy]:
    """Find official copies belonging to another known installation family.

    This is intentionally separate from ``scan_older_copies``: cross-family
    replacement requires an explicit confirmation and must never migrate card
    or history data. Unknown families and unsigned lookalikes are excluded.
    """
    current = Path(current_app).absolute()
    current_family = bundle_family(current)
    allowed = {str(value or "").strip() for value in known_families}
    allowed.discard("")
    allowed.discard(current_family)
    if not current_family or not allowed:
        return []
    include_spotlight = roots is None
    roots = roots or (Path("/Applications"), Path.home() / "Desktop", Path.home() / "Downloads")
    candidates: list[Path] = []
    for root in roots:
        candidates.extend(_iter_apps(Path(root)))
    if spotlight_func is not None:
        try:
            candidates.extend(Path(item) for item in spotlight_func())
        except Exception:
            pass
    elif include_spotlight:
        candidates.extend(spotlight_app_candidates())
    result: list[AppCopy] = []
    seen: set[str] = set()
    current_key = os.path.normcase(os.path.normpath(str(current)))
    for candidate in candidates:
        if not _safe_cleanup_path(candidate) or not candidate.is_dir():
            continue
        absolute = candidate.absolute()
        key = os.path.normcase(os.path.normpath(str(absolute)))
        if key == current_key or key in seen:
            continue
        seen.add(key)
        if not installed_bundle_allowed(absolute):
            continue
        family = bundle_family(absolute)
        if family not in allowed:
            continue
        version = bundle_version(absolute)
        if not version:
            continue
        try:
            verify_func(absolute, version)
        except Exception:
            continue
        result.append(AppCopy(absolute, version, _display_path(absolute)))
    return sorted(result, key=lambda item: (version_key(item.version), item.display_path))


def trash_app_copies(copies: Iterable[AppCopy], trash_func: Callable[[Path], None] = move_to_trash) -> list[str]:
    moved: list[str] = []
    for item in copies:
        trash_func(item.path)
        moved.append(item.display_path)
    return moved
