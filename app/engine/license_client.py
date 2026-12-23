#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Suno Studio 客户端卡密校验  v2

主要变化：
  * **去掉了原版 "服务端连不上就放行" 的伪校验**。无网络/服务器宕机 →
    默认拒绝，可选启用有期限的离线缓存（仅在历史上至少成功在线校验过一次后生效）。
  * 客户端先做本地签名快速预校验（HMAC 校验段格式），错的卡密不发请求。
  * 支持任意 URL（不再限制 127.0.0.1），HTTPS / 公网部署可用。
  * 支持自定义请求超时、重试。
  * 不再泄露完整密钥到日志，状态信息只显示前 8 位。

注意：客户端代码可被攻击者修改，真正的"一卡一机"必须依赖在线服务端状态校验，
本文件只负责与服务端通信、缓存机器码，不负责最终授权判断。
"""
from __future__ import annotations

import hashlib
import hmac
import itertools
import json
import os
import pathlib
import platform
import re
import socket
import ssl
import string
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from typing import Any, Dict, Optional

import sys
import threading
from contextlib import contextmanager
from functools import wraps

import platform_compat as compat

try:
    import channel_config
except Exception:
    channel_config = None  # type: ignore

APP_NAME        = "SunoAutoUploadGUI"
APP_VERSION     = "license-2.0"
DEFAULT_TIMEOUT = 6          # 单次尝试的超时（秒）
DEFAULT_RETRY   = 3          # 可重试错误最多再试几轮
REQUEST_BUDGET_SECONDS = 15.0  # 单个授权请求（含重试、换线路）的总时长上限
PRIVATE_LICENSE_API_URL = (
    channel_config.LICENSE_API_URL
    if channel_config is not None
    else str(os.environ.get("SUNO_LICENSE_API_URL") or "").rstrip("/")
)

# 与服务端一致的密钥格式
KEY_ALPHABET   = string.ascii_uppercase + string.digits
KEY_PATTERN    = re.compile(r"^(?:[A-Z0-9]{4}(-[A-Z0-9]{4}){4}|(?:D01|D07|QTR|HYR|MTH|YRL|LFT)-[A-Z0-9]{4}(-[A-Z0-9]{4}){3})$")
MACHINE_ID_PATTERN = re.compile(r"^[A-F0-9]{32}$")


def _force_utf8_stdio() -> None:
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


_force_utf8_stdio()


def safe_text(value: Any, fallback: str = "operation failed") -> str:
    try:
        text = str(value)
    except Exception:
        return fallback
    text = text.replace("\r", " ").replace("\n", " ").strip()
    return text or fallback


def print_json(data: Dict[str, Any]) -> None:
    # ASCII-only stdout avoids Windows non-UTF-8 console crashes.
    print(json.dumps(data, ensure_ascii=True))


# ── 路径 ─────────────────────────────────────────────────────────────────────
def default_data_root() -> pathlib.Path:
    if os.environ.get("SUNO_APP_ROOT"):
        return pathlib.Path(os.environ["SUNO_APP_ROOT"]).expanduser().resolve()
    return (pathlib.Path.home() / "Documents" / APP_NAME).resolve()


def resource_roots() -> list[pathlib.Path]:
    roots: list[pathlib.Path] = []

    def add(x):
        try:
            p = pathlib.Path(x).resolve()
            if p not in roots:
                roots.append(p)
        except Exception:
            pass

    import sys
    if getattr(sys, "frozen", False):
        add(getattr(sys, "_MEIPASS", pathlib.Path(sys.executable).parent))
        exe_dir = pathlib.Path(sys.executable).resolve().parent
        add(exe_dir)
        add(exe_dir.parent / "Resources")
        add(exe_dir.parent / "Frameworks")
    else:
        add(pathlib.Path(__file__).resolve().parents[1])
    # 3.0.2：正式包把 license_config.json 放在 license_client.py 同目录
    # （Contents/Resources/engine/）。只查 parents[1] 会让离线宽限期变成 0。
    add(pathlib.Path(__file__).resolve().parent)
    return roots


DATA_ROOT    = default_data_root()
LICENSE_FILE = DATA_ROOT / "license.json"
CONFIG_FILE  = DATA_ROOT / "license_config.json"
_WINDOWS_LICENSE_LOCK = threading.RLock()
_WINDOWS_LICENSE_OWNER = threading.local()


@contextmanager
def license_state_lock():
    """Serialize Windows activation, verification, clearing and one-time import."""
    if not compat.IS_WINDOWS:
        yield
        return
    with _WINDOWS_LICENSE_LOCK:
        if getattr(_WINDOWS_LICENSE_OWNER, "active", False):
            yield
            return
        lock_path = LICENSE_FILE.with_suffix(".lock")
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            descriptor = compat.os_open(lock_path, os.O_RDWR | os.O_CREAT | compat.O_NOFOLLOW, 0o600)
        except OSError:
            raise LicenseError("无法访问本机授权记录，请检查目录权限后重试。", "license_state_unavailable") from None
        try:
            # 锁只包住读写 license.json，正常不到 1 秒；等久一点，别把正常排队报成“忙”。
            deadline = time.monotonic() + 30
            while True:
                try:
                    compat.fcntl.flock(descriptor, compat.fcntl.LOCK_EX | compat.fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise LicenseError("另一个风聆Studio窗口正在保存授权，请稍后重试。", "license_state_busy") from None
                    time.sleep(0.1)
                except OSError:
                    raise LicenseError("无法锁定本机授权记录，请稍后重试。", "license_state_unavailable") from None
            _WINDOWS_LICENSE_OWNER.active = True
            try:
                yield
            finally:
                _WINDOWS_LICENSE_OWNER.active = False
        finally:
            os.close(descriptor)


def _serialized_license_state(operation):
    @wraps(operation)
    def locked(*args, **kwargs):
        with license_state_lock():
            return operation(*args, **kwargs)
    return locked


# ── 机器码 ───────────────────────────────────────────────────────────────────
def _cmd_out(cmd: list[str], timeout: int = 8) -> str:
    try:
        # Windows 上读机器码要调 reg / powershell，不加这个会闪出黑色命令行窗口。
        extra = {"creationflags": 0x08000000} if os.name == "nt" else {}
        r = subprocess.run(cmd, text=True, encoding="utf-8", errors="replace",
                           capture_output=True, timeout=timeout, **extra)
        return (r.stdout or "") + "\n" + (r.stderr or "")
    except Exception:
        return ""


# 3.0.2：同一进程里读到的硬件标识缓存下来。以前每次校验都重跑 ioreg/system_profiler，
# 某次探针抖动就可能算出另一种机器码。读不到时不缓存，下次重新读。
_identity_lock = threading.Lock()
_identity_cache: Dict[str, Any] = {}
_IDENTITY_PROBE_ROUNDS = 2


def reset_machine_identity_cache() -> None:
    with _identity_lock:
        _identity_cache.clear()


def _probe_mac_platform_identifiers() -> tuple[str, str]:
    platform_uuid = ""
    serial_number = ""
    txt = _cmd_out(["/usr/sbin/ioreg", "-rd1", "-c", "IOPlatformExpertDevice"])
    uuid_match = re.search(r'"IOPlatformUUID"\s*=\s*"([^"]+)"', txt)
    serial_match = re.search(r'"IOPlatformSerialNumber"\s*=\s*"([^"]+)"', txt)
    if uuid_match:
        platform_uuid = uuid_match.group(1).strip().upper()
    if serial_match:
        serial_number = serial_match.group(1).strip().upper()
    if not platform_uuid or not serial_number:
        txt2 = _cmd_out(["/usr/sbin/system_profiler", "SPHardwareDataType"])
        uuid_match = re.search(r"Hardware UUID[^:]*:\s*(.+)", txt2)
        serial_match = re.search(r"Serial Number[^:]*:\s*(.+)", txt2)
        if not platform_uuid and uuid_match:
            platform_uuid = uuid_match.group(1).strip().upper()
        if not serial_number and serial_match:
            serial_number = serial_match.group(1).strip().upper()
    return platform_uuid, serial_number


def _mac_platform_identifiers() -> tuple[str, str]:
    """Return normalized ``(platform_uuid, serial_number)`` for this Mac.

    ``IOPlatformUUID`` is the primary identity.  The serial number is only a
    fallback: combining every available field made the old identifier change
    whenever one probe temporarily returned fewer fields.  A successful read is
    cached for the life of the process; a failed read is retried once and never
    cached.
    """
    with _identity_lock:
        cached = _identity_cache.get("platform")
    if cached:
        return cached
    platform_uuid, serial_number = "", ""
    for round_index in range(_IDENTITY_PROBE_ROUNDS):
        platform_uuid, serial_number = _probe_mac_platform_identifiers()
        if platform_uuid:
            break
        if serial_number and round_index + 1 >= _IDENTITY_PROBE_ROUNDS:
            break
    if platform_uuid or serial_number:
        with _identity_lock:
            _identity_cache["platform"] = (platform_uuid, serial_number)
    return platform_uuid, serial_number


def _mac_volume_uuid() -> str:
    """Last-resort stable identifier for managed Macs hiding platform data."""
    text = _cmd_out(["/usr/sbin/diskutil", "info", "/"])
    for label in ("Volume UUID", "Disk / Partition UUID"):
        match = re.search(re.escape(label) + r"\s*:\s*([^\s]+)", text)
        if match:
            return match.group(1).strip().upper()
    return ""


def _saved_machine_id() -> str:
    try:
        saved = read_json(LICENSE_FILE)
    except Exception:
        return ""
    return str(saved.get("machine_id") or "").strip().upper() if isinstance(saved, dict) else ""


class MachineIdentityUnavailable(RuntimeError):
    """读不到本机硬件标识；可重试，绝不换一种算法凑出另一个机器码。"""


def mac_hardware_identity() -> str:
    """Stable Mac identity which does not depend on hostname or CPU runtime."""
    platform_uuid, serial_number = _mac_platform_identifiers()
    if platform_uuid:
        return "uuid=" + platform_uuid
    if serial_number:
        return "serial=" + serial_number
    # ioreg 和 system_profiler 都没读到。以前会悄悄换成卷 UUID 或旧算法，
    # 结果机器码变了、被当成换机。现在只有本机原本就绑定在这类标识上
    # （确实隐藏了硬件信息的受管 Mac）时才沿用，否则报可重试的错误。
    saved = _saved_machine_id()
    if saved:
        volume_uuid = _mac_volume_uuid()
        if volume_uuid and _hash_machine_identity("volume=" + volume_uuid, "v3") == saved:
            return "volume=" + volume_uuid
        legacy = "legacy-fallback=" + _legacy_mac_hardware_identity()
        if _hash_machine_identity(legacy, "v3") == saved:
            return legacy
    raise MachineIdentityUnavailable("mac hardware identifiers unavailable")


def _legacy_mac_hardware_identity() -> str:
    """Reproduce the pre-migration Mac identity for server-side rebinding."""
    with _identity_lock:
        parts = list(_identity_cache.get("legacy_parts") or [])
    if not parts:
        txt = _cmd_out(["/usr/sbin/ioreg", "-rd1", "-c", "IOPlatformExpertDevice"])
        for key in ["IOPlatformUUID", "IOPlatformSerialNumber"]:
            match = re.search(r'"' + re.escape(key) + r'"\s*=\s*"([^"]+)"', txt)
            if match:
                parts.append(f"{key}={match.group(1)}")
        if not parts:
            txt2 = _cmd_out(["/usr/sbin/system_profiler", "SPHardwareDataType"])
            for label in ["Hardware UUID", "Serial Number"]:
                match = re.search(re.escape(label) + r"[^:]*:\s*(.+)", txt2)
                if match:
                    parts.append(f"{label}={match.group(1).strip()}")
        if parts:
            with _identity_lock:
                _identity_cache["legacy_parts"] = list(parts)
    parts = list(parts)
    parts.append("node=" + platform.node())
    parts.append("machine=" + platform.machine())
    return "|".join([p for p in parts if p])


# ── Windows 机器码（5.0.1）──────────────────────────────────────────────────
# 5.0.0 每次都重跑 reg.exe + 3 次 PowerShell，某个探针超时就静默丢掉该字段，
# 算出的机器码随之变化。5.0.1 起：每个进程只读一次并缓存；MachineGuid 直接读
# 注册表 64 位视图；CIM 探针失败会重试。
# 失败分两种：每次都一模一样地失败（PowerShell 被杀毒或策略拦住起不来、WMI 坏了
# 对某个类总报错）是这台电脑稳定的状态，按“没有这一项”算——4.3 和 5.0.0 在这种
# 电脑上也是不带这一项算的，服务器绑定的就是这个值；超时或几次结果不一样才是
# 抖动，报可重试错误，绝不拿缺字段的机器码去激活或验证。
_WINDOWS_PROBE_LOCK = threading.Lock()
_WINDOWS_PROBE_CACHE: Dict[str, Any] = {}
_WINDOWS_PROBE_ATTEMPTS = 3
_WINDOWS_PROBE_TIMEOUT = 10
_WINDOWS_PROBE_BUDGET = 40.0
# 抖动失败后短暂记住结果：同一次状态检查里接连两次取机器码时，别再各跑一轮探针。
_WINDOWS_PROBE_FAILURE_COOLDOWN = 5.0
_WINDOWS_CIM_FIELDS = (
    ("SystemUUID",      "Win32_ComputerSystemProduct", "UUID"),
    ("BIOSSerial",      "Win32_BIOS",                  "SerialNumber"),
    ("BaseBoardSerial", "Win32_BaseBoard",             "SerialNumber"),
)
_WINDOWS_PLACEHOLDER_VALUES = frozenset({
    "to be filled by o.e.m.", "default string", "none", "unknown", "system serial number",
})


def _machine_probe_failed() -> "LicenseError":
    return LicenseError("读取本机信息失败，请稍等几秒后重试。", "machine_id_unavailable")


def _reset_windows_machine_cache() -> None:
    """Testing hook: forget this process's Windows hardware probe results."""
    with _WINDOWS_PROBE_LOCK:
        _WINDOWS_PROBE_CACHE.clear()


def _read_windows_machine_guid() -> str:
    """Read MachineGuid from the 64-bit registry view (no reg.exe child process)."""
    try:
        import winreg  # type: ignore
    except ImportError:
        return ""
    access = winreg.KEY_READ | getattr(winreg, "KEY_WOW64_64KEY", 0x0100)
    for attempt in range(_WINDOWS_PROBE_ATTEMPTS):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography",
                                0, access) as key:
                value, _kind = winreg.QueryValueEx(key, "MachineGuid")
            tokens = str(value or "").split()
            # 4.3 用 reg.exe 输出的第一个非空白片段，这里保持同一取值。
            return tokens[0] if tokens else ""
        except FileNotFoundError:
            return ""  # 这台电脑确实没有该值：稳定的结果，不算探针失败。
        except OSError:
            if attempt + 1 < _WINDOWS_PROBE_ATTEMPTS:
                time.sleep(0.1)
    raise _machine_probe_failed()


def _windows_machine_guid() -> str:
    with _WINDOWS_PROBE_LOCK:
        if "guid" not in _WINDOWS_PROBE_CACHE:
            _WINDOWS_PROBE_CACHE["guid"] = _read_windows_machine_guid()
        return _WINDOWS_PROBE_CACHE["guid"]


def _powershell_exe() -> str:
    ps = os.environ.get("SystemRoot", r"C:\Windows") + r"\System32\WindowsPowerShell\v1.0\powershell.exe"
    return ps if pathlib.Path(ps).exists() else "powershell"


def _windows_cim_value(class_name: str, prop: str, deadline: float) -> str:
    """Return one CIM property, or "" when this PC stably has no value for it.

    "" means Windows answered with nothing, or every attempt failed in exactly
    the same non-timeout way (PowerShell blocked from starting, the same error
    exit each time). A timeout, mixed outcomes or a budget cut short are treated
    as flakiness and raise, so a flaky probe never silently drops a field.
    """
    command = (
        "$ProgressPreference='SilentlyContinue'; "
        f"try {{ foreach ($i in @(Get-CimInstance -ClassName {class_name} -ErrorAction Stop)) "
        f"{{ [string]$i.{prop} }} }} catch {{ exit 3 }}"
    )
    extra = {"creationflags": 0x08000000} if os.name == "nt" else {}
    outcomes: list = []
    for attempt in range(_WINDOWS_PROBE_ATTEMPTS):
        remaining = deadline - time.monotonic()
        if remaining <= 1:
            break
        try:
            result = subprocess.run(
                [_powershell_exe(), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                 "-Command", command],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=min(_WINDOWS_PROBE_TIMEOUT, remaining), **extra,
            )
        except subprocess.TimeoutExpired:
            outcomes.append("timeout")
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            outcomes.append(("start", type(exc).__name__, getattr(exc, "winerror", None),
                             getattr(exc, "errno", None)))
        else:
            if result.returncode == 0:
                for line in str(result.stdout or "").splitlines():
                    line = line.strip()
                    if line and not line.lower().startswith(("get-ciminstance", "select-object")):
                        return line
                return ""
            outcomes.append(("exit", result.returncode))
        if attempt + 1 < _WINDOWS_PROBE_ATTEMPTS:
            # 隔开一点再试，给刚开机、WMI 还没起来这类短暂问题留出恢复时间。
            time.sleep(0.5 * (attempt + 1))
    if (len(outcomes) == _WINDOWS_PROBE_ATTEMPTS and "timeout" not in outcomes
            and len(set(outcomes)) == 1):
        return ""  # 每次都同样地失败：这台电脑稳定地读不到这一项。
    raise _machine_probe_failed()


def _windows_cim_parts() -> tuple[str, ...]:
    with _WINDOWS_PROBE_LOCK:
        cached = _WINDOWS_PROBE_CACHE.get("cim")
        if cached is not None:
            return cached
        now = time.monotonic()
        if now < _WINDOWS_PROBE_CACHE.get("cim_retry_after", 0.0):
            raise _machine_probe_failed()
        deadline = now + _WINDOWS_PROBE_BUDGET
        parts = []
        try:
            for label, class_name, prop in _WINDOWS_CIM_FIELDS:
                value = _windows_cim_value(class_name, prop, deadline)
                if value and value.lower() not in _WINDOWS_PLACEHOLDER_VALUES:
                    parts.append(f"{label}={value}")
        except LicenseError:
            _WINDOWS_PROBE_CACHE["cim_retry_after"] = time.monotonic() + _WINDOWS_PROBE_FAILURE_COOLDOWN
            raise
        _WINDOWS_PROBE_CACHE["cim"] = tuple(parts)
        return _WINDOWS_PROBE_CACHE["cim"]


def windows_hardware_identity(*, machine_guid: str | None = None) -> str:
    guid = _windows_machine_guid() if machine_guid is None else machine_guid
    parts = ["MachineGuid=" + guid] if guid else []
    parts.extend(_windows_cim_parts())

    if not parts:
        parts.append("computer=" + (os.environ.get("COMPUTERNAME") or platform.node()))
        parts.append("user=" + (os.environ.get("USERNAME") or ""))
        parts.append("machine=" + platform.machine())
    return "|".join([p for p in parts if p])


def generic_hardware_identity() -> str:
    parts = [
        "system="    + platform.system(),
        "node="      + platform.node(),
        "machine="   + platform.machine(),
        "processor=" + platform.processor(),
    ]
    return "|".join([p for p in parts if p])


def hardware_identity() -> str:
    system = platform.system().lower()
    if system == "windows":
        return windows_hardware_identity()
    if system == "darwin":
        return mac_hardware_identity()
    return generic_hardware_identity()


def _hash_machine_identity(identity: str, scheme: str = "v2") -> str:
    raw = f"SunoAutoUploadGUI:{scheme}|" + identity
    return hashlib.sha256(raw.encode("utf-8", "ignore")).hexdigest()[:32].upper()


def _windows_machine_anchor(guid: str, machine: str) -> str:
    return hashlib.sha256(f"{guid.casefold()}|{machine}".encode("utf-8")).hexdigest() if guid else ""


def _windows_matches_historical_id(saved: str, identity: str) -> bool:
    if not isinstance(saved, str) or not MACHINE_ID_PATTERN.fullmatch(saved):
        return False
    if saved == _hash_machine_identity(identity):
        return True
    parts = identity.split("|")
    if not parts[0].startswith("MachineGuid=") or len(parts) not in {2, 3, 4}:
        return False
    # Old versions kept their first successful value even when a CIM property
    # was absent. Only accept subsets anchored to this Windows installation.
    return any(
        saved == _hash_machine_identity("|".join((parts[0], *present)))
        for size in range(len(parts) - 1)
        for present in itertools.combinations(parts[1:], size)
    )


def windows_legacy_machine_matches(saved: str, current: str) -> bool:
    """导入的旧记录，机器码是否就是这台电脑算出来的（同一个 MachineGuid）。

    只认两种：等于本机现算的机器码；或者用本机 MachineGuid 加各字段组合重算能对上
    （4.3 某次少读了一个字段时绑定的值）。旧记录里自带的 ``windows_machine_anchor``
    一律不看：它是 MachineGuid 加机器码的无密钥哈希，在目标电脑上谁都能重算，
    拿来证明“属于本机”等于没有证明。4.3 也从没写过这个字段。
    """
    if not isinstance(saved, str) or not MACHINE_ID_PATTERN.fullmatch(saved):
        return False
    if saved == current:
        return True
    guid = _windows_machine_guid()
    return _windows_matches_historical_id(saved, windows_hardware_identity(machine_guid=guid))


def machine_id() -> str:
    system = platform.system().lower()
    if system == "windows":
        guid = _windows_machine_guid()
        # 主文件写坏时用备份里已被服务器认可的机器码，不重新计算出另一个值。
        cached = _read_license_state()
        if not isinstance(cached, dict):
            cached = {}
        cached_machine = cached.get("machine_id")
        proof = cached.get("last_verify") or cached.get("activation")
        can_reuse = (isinstance(cached_machine, str) and MACHINE_ID_PATTERN.fullmatch(cached_machine)
                     and isinstance(proof, dict) and proof.get("ok") is True
                     and proof.get("serviceFingerprint") == _expected_service_fingerprint())
        # 锚点只用来挡住无意中拷到别的电脑上的 license.json（那边 MachineGuid 不同）；
        # 它没有密钥，挡不住故意重算，一机一码最终靠服务器绑定。
        anchor = cached.get("windows_machine_anchor")
        if can_reuse and guid and anchor == _windows_machine_anchor(guid, cached_machine):
            return cached_machine
        identity = windows_hardware_identity(machine_guid=guid)
        if can_reuse and not anchor and _windows_matches_historical_id(cached_machine, identity):
            return cached_machine
        return _hash_machine_identity(identity)
    # 永远从当前硬件派生（同一进程内缓存硬件读数）。Mac 读不到硬件信息时抛可重试的
    # LicenseError，不换算法凑出另一个机器码。
    try:
        identity = hardware_identity()
    except MachineIdentityUnavailable as exc:
        raise LicenseError(
            "暂时读不到本机硬件信息，请稍后重试；卡密不需要更换。如持续出现，请复制排障信息发给客服。",
            error_code="machine_id_unavailable",
        ) from exc
    return _hash_machine_identity(identity, "v3" if system == "darwin" else "v2")


_WINDOWS_WARM_LOCK = threading.Lock()
_WINDOWS_WARM_THREAD: Optional[threading.Thread] = None


def _warm_windows_probes() -> None:
    try:
        windows_hardware_identity()
    except Exception:
        pass  # 激活或验证时会再读一次，并把错误报给客户。


def peek_machine_id() -> str:
    """给界面展示用：Windows 探针还没跑完就在后台开始读、立即返回空，不让页面干等。

    后台读完后，激活和验证直接用缓存，不会再跑一轮探针；它们若赶在读完之前开始，
    会在探针锁上等这一轮读完再用结果。其他系统照常同步计算。
    """
    global _WINDOWS_WARM_THREAD
    if platform.system().lower() != "windows":
        return machine_id()
    with _WINDOWS_PROBE_LOCK:
        ready = "guid" in _WINDOWS_PROBE_CACHE and "cim" in _WINDOWS_PROBE_CACHE
    if ready:
        try:
            return machine_id()
        except LicenseError:
            return ""
    with _WINDOWS_WARM_LOCK:
        if _WINDOWS_WARM_THREAD is None or not _WINDOWS_WARM_THREAD.is_alive():
            _WINDOWS_WARM_THREAD = threading.Thread(
                target=_warm_windows_probes, name="windows-machine-id-probe", daemon=True)
            _WINDOWS_WARM_THREAD.start()
    return ""


def legacy_machine_id() -> str:
    """Return the identifier emitted by versions before the Mac v3 scheme."""
    system = platform.system().lower()
    if system == "windows":
        # Windows 从未换过机器码算法：旧码就是当前（已被服务器认可的）机器码。
        return machine_id()
    if system == "darwin":
        identity = _legacy_mac_hardware_identity()
    else:
        identity = hardware_identity()
    return _hash_machine_identity(identity)


def machine_label() -> str:
    user = os.environ.get("USERNAME") or os.environ.get("USER") or os.environ.get("LOGNAME") or ""
    host = socket.gethostname() or platform.node() or platform.system().lower()
    return f"{user}@{host} ({platform.system()} {platform.machine()})"


# ── 配置 / 持久化 ────────────────────────────────────────────────────────────
def read_json(p: pathlib.Path) -> Dict[str, Any]:
    try:
        return json.loads(p.read_text(encoding="utf-8-sig"))
    except Exception:
        return {}


def _windows_read_license_record() -> Dict[str, Any]:
    """Windows：杀毒或索引短暂占用 license.json 时重试，别把它当成“没有授权记录”。

    读不到就会丢掉已认可的机器码，重新计算出的值可能与服务器绑定的不一致。
    """
    for attempt in range(10):
        try:
            data = json.loads(LICENSE_FILE.read_text(encoding="utf-8-sig"))
            return data if isinstance(data, dict) else {}
        except FileNotFoundError:
            return {}
        except PermissionError:
            if attempt < 9:
                time.sleep(0.1)
        except Exception:
            return {}
    return {}


def write_json(p: pathlib.Path, data: Dict[str, Any]) -> None:
    """原子写入：同目录唯一临时文件 → fsync → os.replace。并发写不会互相删掉临时文件。"""
    import tempfile
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix="." + p.name + ".", suffix=".tmp", dir=str(p.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if compat.IS_WINDOWS:
            _windows_replace_retrying(pathlib.Path(tmp_name), p)
        else:
            os.replace(tmp_name, p)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _windows_replace_retrying(tmp: pathlib.Path, target: pathlib.Path, attempts: int = 10) -> None:
    """Windows：杀毒或索引短暂占用 license.json 时，替换会报 PermissionError，稍等重试。"""
    for attempt in range(attempts):
        try:
            os.replace(tmp, target)
            return
        except PermissionError:
            if attempt + 1 >= attempts:
                try:
                    tmp.unlink()
                except OSError:
                    pass
                raise
            time.sleep(0.1)


def _config() -> Dict[str, Any]:
    """合并 用户目录 + 资源目录 的 license_config.json。"""
    merged: Dict[str, Any] = {}
    for root in resource_roots():
        c = read_json(root / "license_config.json")
        if c:
            merged.update(c)
    user_cfg = read_json(CONFIG_FILE)
    if user_cfg:
        merged.update(user_cfg)
    return merged


def license_api_url() -> str:
    # 正式构建永久锁定唯一授权服务。旧配置、环境变量和参考文件都不能改变去向。
    return PRIVATE_LICENSE_API_URL


def _expected_service_fingerprint() -> str:
    return str(getattr(channel_config, "AUTH_SERVICE_FINGERPRINT", "") or "").strip()


def _validate_service_identity(data: Dict[str, Any], request_id: str) -> Dict[str, Any]:
    """验证授权服务身份，不向客户暴露服务地址或渠道信息。"""
    if not isinstance(data, dict):
        raise LicenseError("授权服务响应异常，请稍后重试。", "server_error", request_id,
                           detail_code="invalid_response", transport=True)
    server_request_id = str(data.get("requestId") or request_id).strip()[:64]
    data["requestId"] = server_request_id
    expected = _expected_service_fingerprint()
    actual = str(data.get("serviceFingerprint") or "").strip()
    if expected and expected != "development" and actual != expected:
        raise LicenseError(
            "当前安装包与授权服务不匹配，请重新下载最新版；若持续出现，请复制排障信息发给客服。",
            error_code="auth_endpoint_mismatch", request_id=server_request_id,
        )
    return data


PREFLIGHT_BUDGET_SECONDS = 12.0


def _update_platform() -> str:
    system = platform.system().lower()
    if system == "darwin":
        return "mac"
    if system == "windows":
        return "windows"
    return system or "unknown"


def fetch_service_identity(*, timeout: float = DEFAULT_TIMEOUT, retries: int = DEFAULT_RETRY,
                           budget: Optional[float] = PREFLIGHT_BUDGET_SECONDS,
                           strict_http: bool = False) -> Dict[str, Any]:
    """只向配置的授权地址读取服务身份，不跟随任何跳转，不发送卡密或机器码。

    首选 POST 空 JSON 到 /api/verify：授权服务直接返回 serviceFingerprint
    （"缺少卡密"，没有副作用，也不会 302 到别的主机）。旧服务没带指纹时，
    才回退到不跟随跳转的 GET /api/update?platform=<本机平台>，遇到 3xx 报 preflight_redirect。
    """
    base = license_api_url()
    started = time.monotonic()
    data = _post_json(f"{base}/api/verify", {}, timeout, retries, budget=budget, strict_http=strict_http)
    if isinstance(data, dict) and str(data.get("serviceFingerprint") or "").strip():
        return data
    machine = platform.machine().strip().lower()
    arch = "arm64" if machine in {"arm64", "aarch64"} else "x86_64"
    query = urllib.parse.urlencode({"platform": _update_platform(), "arch": arch})
    remaining = None if budget is None else max(1.0, float(budget) - (time.monotonic() - started))
    try:
        return _get_json(f"{base}/api/update?{query}", timeout, 0, strict_http=strict_http, budget=remaining)
    except LicenseError as exc:
        if getattr(exc, "detail_code", "") == "redirect_refused":
            error = LicenseError("授权服务预检遇到跳转", error_code="preflight_redirect",
                                 detail_code="preflight_redirect", transport=True)
            error.route = str(getattr(exc, "route", "") or "")  # type: ignore[attr-defined]
            raise error from exc
        raise


def _preflight_license_service_identity() -> None:
    """激活前先用只读请求校验服务身份。

    必须在 ``/api/activate`` 之前完成，避免安装包/服务不匹配时
    卡密已在错误的服务上被绑定，客户端才看到错误。
    """
    expected = _expected_service_fingerprint()
    if not expected or expected == "development":
        return
    request_id = uuid.uuid4().hex[:12].upper()
    try:
        data = fetch_service_identity()
    except LicenseError as exc:
        redirect = getattr(exc, "error_code", "") == "preflight_redirect"
        error = LicenseError(
            "授权服务连接预检失败，请检查网络后重试；如持续出现，请复制排障信息发给客服。",
            error_code="preflight_redirect" if redirect else "preflight_unreachable",
            request_id=request_id,
            detail_code=getattr(exc, "detail_code", "") or "unknown_network_error",
            transport=True,
        )
        error.route = str(getattr(exc, "route", "") or "")  # type: ignore[attr-defined]
        raise error from exc
    _validate_service_identity(data, request_id)


def _post_license(path: str, body: Dict[str, Any]) -> Dict[str, Any]:
    request_id = uuid.uuid4().hex[:12].upper()
    payload = dict(body)
    payload["request_id"] = request_id
    try:
        data = _post_json(license_api_url() + path, payload)
    except LicenseError as exc:
        # 客户提示和诊断报告都不能回显授权地址。
        error = LicenseError(
            "无法连接授权服务，请检查网络后重试。",
            error_code="network_unreachable", request_id=request_id,
            detail_code=getattr(exc, "detail_code", "") or "unknown_network_error",
            transport=True,
        )
        error.route = str(getattr(exc, "route", "") or "")  # type: ignore[attr-defined]
        raise error from exc
    return _validate_service_identity(data, request_id)


MAX_OFFLINE_CACHE_HOURS = 24


def offline_cache_hours() -> int:
    """允许的离线缓存小时数。

    产品固定 24 小时：配置文件缺失或写坏时仍是 24，配置只能缩短，不能超过 24。
    """
    cfg = _config()
    raw = cfg.get("offline_cache_hours") if isinstance(cfg, dict) else None
    if raw is None or raw == "":
        return MAX_OFFLINE_CACHE_HOURS
    try:
        configured = int(raw)
    except Exception:
        return MAX_OFFLINE_CACHE_HOURS
    return max(0, min(MAX_OFFLINE_CACHE_HOURS, configured))


# ── 数据结构 ─────────────────────────────────────────────────────────────────
class LicenseError(RuntimeError):
    def __init__(self, message: str, error_code: str = "", request_id: str = "", detail_code: str = "",
                 *, transport: bool = False):
        super().__init__(message)
        self.error_code = str(error_code or "")
        self.request_id = str(request_id or "")
        self.detail_code = str(detail_code or "")
        # True 只表示请求没有拿到服务器的业务答复（断网、VPN、TLS、超时、5xx）。
        # 服务器明确拒绝（不存在/过期/作废/换机）永远是 False，不能被缓存覆盖。
        self.transport = bool(transport)


# 服务器明确给出的拒绝：任何缓存、降级都不能覆盖。
EXPLICIT_REJECTION_CODES = frozenset({
    "key_not_found", "expired", "disabled", "machine_mismatch", "not_activated",
    "machine_rebind_required",
})


def is_transport_failure(exc: Any) -> bool:
    """只有传输层失败（没拿到服务器业务答复）才返回 True。"""
    if not isinstance(exc, LicenseError):
        return False
    if str(getattr(exc, "error_code", "") or "") in EXPLICIT_REJECTION_CODES:
        return False
    return bool(getattr(exc, "transport", False))


# 服务器 errorCode 的笼统写法：当作没有错误码，继续按 status / message 判断。
_GENERIC_SERVER_CODES = frozenset({"", "error", "license_error", "failed", "fail", "unknown"})
_SERVER_CODE_ALIASES = {
    "not_found": "key_not_found",
    "key_missing": "key_not_found",
    "invalid_key": "key_not_found",
    "mismatch": "machine_mismatch",
    "machine_bound": "machine_mismatch",
    "bound_other_machine": "machine_mismatch",
    "revoked": "disabled",
    "inactive": "not_activated",
}


def _server_error_code(data: Dict[str, Any]) -> str:
    explicit = str(data.get("errorCode") or "").strip().lower()
    if explicit.startswith("license_"):
        # 雪峰服务器：LICENSE_ERROR 是笼统码，LICENSE_MACHINE_MISMATCH 这类才有含义。
        explicit = explicit[len("license_"):]
    explicit = _SERVER_CODE_ALIASES.get(explicit, explicit)
    if explicit and explicit not in _GENERIC_SERVER_CODES:
        return explicit
    status = str(data.get("status") or "").strip().lower()
    message = str(data.get("message") or "")
    if "不存在" in message:
        return "key_not_found"
    if status == "not_activated" or "尚未激活" in message or "未激活" in message:
        return "not_activated"
    if (status == "machine_mismatch"
            or ("机器" in message or "设备" in message or "电脑" in message)
            and ("绑定" in message or "不匹配" in message or "不一致" in message)):
        return "machine_mismatch"
    if status == "expired" or "过期" in message:
        return "expired"
    if status == "disabled" or "禁用" in message or "作废" in message:
        return "disabled"
    if "缺少" in message or "格式" in message:
        return "bad_request"
    return "server_error"


def _license_error_message(code: str, fallback: str) -> str:
    messages = {
        "key_not_found": ("卡密不存在。请复制粘贴卡密，不要照着截图手打（O 和 0、I 和 1、L 容易看错）；"
                          "燃音 Music、燃音 Video（视频下载神器）的卡密要在对应软件里激活。"
                          "确认无误仍不行，请复制排障信息发给客服。"),
        "not_activated": "这张卡密尚未激活，请重新点击激活。",
        "machine_mismatch": "这张卡密已绑定另一台电脑，请联系客服解绑。",
        "machine_rebind_required": "检测到旧版机器码发生变化，请联系客服解绑一次；重新激活后机器码将保持稳定。",
        "expired": "这张卡密已过期，请联系客服续期。",
        "disabled": "这张卡密已作废，请联系客服。",
        "bad_request": "卡密或机器信息不完整，请重新复制卡密后重试。",
        "server_error": "授权服务临时异常，请稍后重试。",
    }
    return messages.get(code, str(fallback or "激活失败，请稍后重试。"))


@dataclass
class LicenseResult:
    ok: bool
    status: str
    message: str
    data: Dict[str, Any]


# ── 本地预校验 ───────────────────────────────────────────────────────────────
def looks_like_key(key: str) -> bool:
    return bool(KEY_PATTERN.match((key or "").strip().upper()))


# 粘贴卡密时常见的“看不见的字符”和各种横线。网页端 doActivate 用同一套规则。
_KEY_INVISIBLE_RE = re.compile("[\u200b-\u200f\u2028\u2029\u202a-\u202e\u2060-\u2064\ufeff\u00ad\u180e]")
_KEY_DASH_RE = re.compile("[\u2010-\u2015\u2212\u2043\ufe58\ufe63\uff0d\u30fc\u2e3a\u2e3b]")
_KEY_PREFIXES = "D01|D07|QTR|HYR|MTH|YRL|LFT"
_KEY_SEP = r"[\s\-]*"
_KEY_GROUP = r"([A-Z0-9]{4})"
# 前缀卡密：前缀 + 4 组。允许分隔符缺失或是空格；两个卡密粘在一起时只取第一个。
# 前缀前面不能紧挨字母数字：否则 XMTH-ABCD-… 这类合法的无前缀卡密会被截成 MTH-ABCD-…。
_PREFIXED_KEY_RE = re.compile(
    r"(?:^|[^A-Z0-9])(" + _KEY_PREFIXES + r")" + (_KEY_SEP + _KEY_GROUP) * 4
    + r"(?=$|[^A-Z0-9]|(?:" + _KEY_PREFIXES + r"))"
)
# 无前缀卡密：5 组，前后不能紧挨其他字母数字。
_GENERIC_KEY_RE = re.compile(
    r"(?:^|[^A-Z0-9])" + _KEY_GROUP + (_KEY_SEP + _KEY_GROUP) * 4 + r"(?![A-Z0-9])"
)


def normalize_license_key(text: Any) -> str:
    """把客户粘贴的内容整理成标准卡密 ``PFX-XXXX-XXXX-XXXX-XXXX``。

    NFKC（全角转半角）→ 去零宽字符/BOM → 各种横线统一为 ``-`` → 大写 →
    从整段文字里找出第一张卡密并按标准格式重排。找不到时返回去掉空白后的原文，
    交给格式校验报错。不会猜测 O/0、I/1 这类字符。
    """
    import unicodedata
    cleaned = unicodedata.normalize("NFKC", str(text or ""))
    cleaned = _KEY_INVISIBLE_RE.sub("", cleaned)
    cleaned = _KEY_DASH_RE.sub("-", cleaned).upper()
    compact = re.sub(r"\s+", "", cleaned)
    if KEY_PATTERN.match(compact):
        return compact  # 已经是完整的标准卡密：原样返回，绝不改写
    match = _PREFIXED_KEY_RE.search(cleaned)
    if match:
        return "-".join(match.groups())
    match = _GENERIC_KEY_RE.search(cleaned)
    if match:
        return "-".join(match.groups())
    return re.sub(r"\s+", "", cleaned)


# ── 网络 ─────────────────────────────────────────────────────────────────────
def network_detail_code(exc: Any) -> str:
    """把底层网络异常归一化为安全、稳定的原因码，不包含地址或账号信息。"""
    current = exc
    seen: set[int] = set()
    chain: list[Any] = []
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append(current)
        if isinstance(current, urllib.error.URLError) and getattr(current, "reason", None) is not None:
            current = current.reason
        else:
            current = getattr(current, "__cause__", None) or getattr(current, "__context__", None)
    text = " ".join(safe_text(item).lower() for item in chain)
    if any(isinstance(item, socket.gaierror) for item in chain) or "name or service not known" in text or "nodename nor servname" in text:
        return "dns_failure"
    if any(isinstance(item, (TimeoutError, socket.timeout)) for item in chain) or "timed out" in text or "timeout" in text:
        return "timeout"
    if any(isinstance(item, ssl.SSLCertVerificationError) for item in chain) or "certificate verify" in text:
        return "tls_certificate"
    if any(isinstance(item, ConnectionRefusedError) for item in chain) or "connection refused" in text:
        return "connection_refused"
    if any(isinstance(item, ConnectionResetError) for item in chain) or "connection reset" in text or "reset by peer" in text:
        return "connection_reset"
    if "proxy" in text or "tunnel connection failed" in text:
        return "proxy_failure"
    if "remote end closed" in text or "connection aborted" in text:
        return "connection_closed"
    if any(isinstance(item, ssl.SSLError) for item in chain) or "ssl" in text or "tls" in text:
        return "tls_handshake"
    if isinstance(exc, urllib.error.HTTPError):
        return "server_error" if int(getattr(exc, "code", 0) or 0) >= 500 else "http_error"
    if isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError)) or "json" in text:
        return "invalid_response"
    return "unknown_network_error"


# 2.8.1：Mac 时钟慢一分钟以上时，Suno 的每个登录都会因签发时间被拒，客户只看到“连不上”。
# 用授权服务器响应里的 HTTP Date 估算本机时间偏差，只用于界面提示。
_clock_skew: Dict[str, float] = {}


def _observe_server_date(headers: Any, started: float, finished: float) -> None:
    try:
        from email.utils import parsedate_to_datetime
        server = parsedate_to_datetime(str(headers.get("Date") or "")).timestamp()
    except Exception:
        return
    if finished - started > 10:
        return  # 往返太慢，估不准
    _clock_skew.update(seconds=(started + finished) / 2 - server, at=finished)


def clock_skew_seconds(max_age: float = 24 * 3600) -> Optional[float]:
    """本机时间减服务器时间（秒）；正数表示本机快。没有近期观测时返回 None。"""
    at = _clock_skew.get("at")
    if at is None or time.time() - at > max_age:
        return None
    return _clock_skew.get("seconds")


# ── 授权请求传输层 ───────────────────────────────────────────────────────────
# 3.0.2：不再用全局 urlopen。全局 opener 第一次调用时读一次系统代理，之后整个
# 进程都用它；客户中途开关 VPN/Clash 后只有重启才恢复。现在每次尝试都新建
# opener：先直连授权服务器，连接/DNS/TLS/超时失败后再用【当场读取】的系统代理。
# 卡密只发给配置的授权地址：任何 POST 跳转都拒绝，GET 也不跟随跨主机跳转。

# 这些原因值得过一会儿再试一次（偶发握手失败、被重置、超时、服务端 5xx）。
_RETRYABLE_DETAILS = frozenset({"tls_handshake", "connection_reset", "connection_closed", "timeout", "server_error"})
# 这些原因说明这条线路没连上服务器，换一条线路（直连 ↔ 系统代理）可能就通。
_ROUTE_FALLBACK_DETAILS = frozenset({
    "dns_failure", "timeout", "tls_certificate", "tls_handshake", "connection_refused",
    "connection_reset", "proxy_failure", "connection_closed", "unknown_network_error",
})
_PROXY_ROUTE_MEMORY_SECONDS = 600.0

_transport_lock = threading.Lock()
_ssl_context_cache: Dict[str, Any] = {}
_route_memory: Dict[str, Any] = {}
_last_transport: Dict[str, Any] = {}


class _RedirectRefused(urllib.error.HTTPError):
    """授权请求遇到了不允许跟随的跳转。"""


class _LicenseRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, allow_same_host_get: bool):
        super().__init__()
        self.allow_same_host_get = bool(allow_same_host_get)

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        old = urllib.parse.urlsplit(req.full_url)
        new = urllib.parse.urlsplit(urllib.parse.urljoin(req.full_url, newurl))
        same_host = (old.scheme, (old.hostname or "").lower(), old.port) == \
                    (new.scheme, (new.hostname or "").lower(), new.port)
        if self.allow_same_host_get and req.get_method() == "GET" and same_host:
            return super().redirect_request(req, fp, code, msg, headers, newurl)
        raise _RedirectRefused(req.full_url, code, "redirect refused", headers, fp)


def _license_ssl_context() -> ssl.SSLContext:
    """系统默认证书 + certifi（正式包自带）。只对授权请求使用。"""
    with _transport_lock:
        ctx = _ssl_context_cache.get("ctx")
        if ctx is not None:
            return ctx
        ctx = ssl.create_default_context()
        source = "system"
        try:
            import certifi  # type: ignore
            ctx.load_verify_locations(cafile=certifi.where())
            source = "system+certifi"
        except Exception:
            pass
        _ssl_context_cache.update(ctx=ctx, source=source)
        return ctx


def _system_proxies_for(url: str) -> Dict[str, str]:
    """每次当场读取系统/环境代理（不缓存）；只保留与目标协议相关的项。"""
    try:
        proxies = urllib.request.getproxies()
    except Exception:
        return {}
    scheme = urllib.parse.urlsplit(url).scheme.lower()
    host = urllib.parse.urlsplit(url).hostname or ""
    selected = {k: v for k, v in (proxies or {}).items() if k in {scheme, "no"} and v}
    if scheme not in selected:
        return {}
    try:
        if host and urllib.request.proxy_bypass(host):
            return {}
    except Exception:
        pass
    return selected


def _redacted_proxy(value: str) -> str:
    """只保留代理的协议、主机和端口，去掉用户名密码。"""
    try:
        parts = urllib.parse.urlsplit(value if "://" in value else f"http://{value}")
        host = parts.hostname or ""
        return f"{parts.scheme}://{host}:{parts.port}" if parts.port else f"{parts.scheme}://{host}"
    except Exception:
        return "unparsable"


def _certificate_issuer(der: bytes) -> Dict[str, str]:
    """从服务器证书里只取签发者的 O 和 CN；解析不了返回空。"""
    try:
        from cryptography import x509  # type: ignore
        from cryptography.x509.oid import NameOID  # type: ignore
        cert = x509.load_der_x509_certificate(der)
        def _first(oid: Any) -> str:
            attrs = cert.issuer.get_attributes_for_oid(oid)
            return str(attrs[0].value)[:80] if attrs else ""
        return {"organization": _first(NameOID.ORGANIZATION_NAME), "commonName": _first(NameOID.COMMON_NAME)}
    except Exception:
        pass
    try:
        import tempfile
        pem = ssl.DER_cert_to_PEM_cert(der)
        with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False) as handle:
            handle.write(pem)
            temp_path = handle.name
        try:
            decoded = ssl._ssl._test_decode_cert(temp_path)  # type: ignore[attr-defined]
        finally:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
        fields = {k: v for rdn in decoded.get("issuer", ()) for k, v in rdn}
        return {"organization": str(fields.get("organizationName", ""))[:80],
                "commonName": str(fields.get("commonName", ""))[:80]}
    except Exception:
        return {}


# 授权站点证书正常由 Let's Encrypt 签发；签发者换成别家，多半是加速器、安全软件或代理在拦截 HTTPS。
_EXPECTED_ISSUER_ORGANIZATIONS = frozenset({"let's encrypt"})


def tls_diagnostics(timeout: float = 5.0) -> Dict[str, Any]:
    """只给客服看的连接诊断：授权域名、直连握手拿到的证书签发者、系统代理、本机与服务器时差。

    直连做一次 TLS 握手（不校验证书，只为读出签发者；不发任何 HTTP 请求、卡密或机器码）。
    任何一步失败都只记原因，不抛异常。
    """
    url = license_api_url()
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").lower()
    port = parts.port or 443
    result: Dict[str, Any] = {"host": host}
    try:
        proxies = urllib.request.getproxies() or {}
        result["systemProxy"] = {k: _redacted_proxy(str(v)) for k, v in proxies.items()
                                 if k in {"http", "https", "all"} and v}
    except Exception:
        result["systemProxy"] = {}
    skew = clock_skew_seconds()
    result["clockSkewSeconds"] = round(skew) if isinstance(skew, (int, float)) else None
    if not host or parts.scheme != "https":
        result["handshake"] = "skipped"
        return result
    try:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        with socket.create_connection((host, port), timeout=max(1.0, float(timeout))) as raw:
            with ctx.wrap_socket(raw, server_hostname=host) as tls:
                der = tls.getpeercert(binary_form=True) or b""
                result["tlsVersion"] = str(tls.version() or "")
        issuer = _certificate_issuer(der) if der else {}
        result["handshake"] = "ok"
        result["issuer"] = issuer
        organization = str(issuer.get("organization") or "").strip().lower()
        result["interceptSuspected"] = bool(organization) and organization not in _EXPECTED_ISSUER_ORGANIZATIONS
    except Exception as exc:
        result["handshake"] = network_detail_code(exc)
    return result


def _routes_for(url: str) -> list[tuple[str, Dict[str, str]]]:
    routes: list[tuple[str, Dict[str, str]]] = [("direct", {})]
    proxies = _system_proxies_for(url)
    if proxies:
        routes.append(("system_proxy", proxies))
        with _transport_lock:
            remembered = _route_memory.get("proxy_ok_at")
        if remembered and time.monotonic() - remembered < _PROXY_ROUTE_MEMORY_SECONDS:
            routes.reverse()  # 上次只有代理走得通：先试代理，直连仍作为备用
    return routes


def _build_license_opener(proxies: Dict[str, str], allow_same_host_get: bool) -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(
        urllib.request.ProxyHandler(dict(proxies)),
        urllib.request.HTTPSHandler(context=_license_ssl_context()),
        _LicenseRedirectHandler(allow_same_host_get),
    )


def _record_transport(route: str, detail_code: str, attempts: int, started: float, ok: bool,
                      route_details: Optional[list] = None) -> None:
    with _transport_lock:
        _last_transport.clear()
        _last_transport.update(
            route=route, detailCode=detail_code, attempts=attempts, ok=ok,
            elapsedMs=int((time.monotonic() - started) * 1000), at=int(time.time()),
            certificates=str(_ssl_context_cache.get("source") or ""),
        )
        if route_details:
            # 最后一轮每条线路各自的失败原因，例如直连握手失败、代理被拒。
            _last_transport["routeDetails"] = [
                {"route": str(r), "detailCode": str(d)} for r, d in route_details[:4]
            ]
        if ok and route == "system_proxy":
            _route_memory["proxy_ok_at"] = time.monotonic()
        elif ok and route == "direct":
            _route_memory.pop("proxy_ok_at", None)


def last_transport_info() -> Dict[str, Any]:
    """最近一次授权请求走的线路和结果；不含地址、卡密或机器码。"""
    with _transport_lock:
        return dict(_last_transport)


def _most_informative_failure(failures: list[tuple[str, str]]) -> tuple[str, str]:
    """一轮里各线路的失败，挑最能说明问题的那条报告：可重试的优先，其次直连。"""
    for route, detail in failures:
        if detail in _RETRYABLE_DETAILS:
            return route, detail
    for route, detail in failures:
        if route == "direct":
            return route, detail
    return failures[-1]


def _license_request(method: str, url: str, data: Optional[bytes], headers: Dict[str, str], *,
                     timeout: float, retries: int, budget: Optional[float],
                     strict_http: bool = False, allow_same_host_get: bool = False) -> Dict[str, Any]:
    started = time.monotonic()
    total_budget = float(budget) if budget is not None else REQUEST_BUDGET_SECONDS
    deadline = started + max(0.5, total_budget)
    last_err: Optional[Exception] = None
    detail = "unknown_network_error"
    last_route = ""
    attempts = 0
    route_details: list[tuple[str, str]] = []
    for round_index in range(max(1, int(retries) + 1)):
        round_failures: list[tuple[str, str]] = []
        routes = _routes_for(url)
        for route_index, (route, proxies) in enumerate(routes):
            remaining = deadline - time.monotonic()
            if remaining < 0.3:
                break
            # 后面还有线路时给它们留出时间：直连被黑洞（一直超时）也不会吃光预算，
            # 系统代理那条仍然能试到。预算够大（正常校验 15 秒）时等同于原来的单次超时。
            attempt_timeout = max(0.3, min(float(timeout), remaining / (len(routes) - route_index)))
            attempts += 1
            last_route = route
            req = urllib.request.Request(url, data=data, method=method, headers=headers)
            opened = time.time()
            try:
                opener = _build_license_opener(proxies, allow_same_host_get)
                with opener.open(req, timeout=attempt_timeout) as resp:
                    _observe_server_date(resp.headers, opened, time.time())
                    raw = resp.read().decode("utf-8", "replace")
                    result = json.loads(raw) if raw else {}
                _record_transport(route, "", attempts, started, True)
                return result
            except _RedirectRefused as exc:
                # 跳转说明请求到了服务器，但目标不对：不换线路、不重试，也不跟过去。
                exc.close()
                last_err, detail = exc, "redirect_refused"
                _record_transport(route, detail, attempts, started, False)
                error = LicenseError("授权服务返回了意外跳转", detail_code=detail, transport=True)
                error.route = route  # type: ignore[attr-defined]
                raise error from exc
            except urllib.error.HTTPError as exc:
                _observe_server_date(exc.headers, opened, time.time())
                if strict_http:
                    _record_transport(route, "http_error", attempts, started, False)
                    raise
                try:
                    body = json.loads(exc.read().decode("utf-8", "replace"))
                except Exception:
                    body = None
                status = int(exc.code or 0)
                if isinstance(body, dict) and (status < 500 or _server_error_code(body) in EXPLICIT_REJECTION_CODES):
                    # 业务答复（4xx 带 JSON，或 5xx 里明确写着拒绝原因）。
                    _record_transport(route, "", attempts, started, True)
                    return body
                last_err = exc
                round_failures.append((route, "server_error" if status >= 500 else "http_error"))
                break  # 服务器已收到请求，换线路没有意义
            except Exception as exc:
                last_err = exc
                route_detail = network_detail_code(exc)
                round_failures.append((route, route_detail))
                if route_detail in _ROUTE_FALLBACK_DETAILS:
                    continue
                break
        if round_failures:
            route_details = round_failures
            last_route, detail = _most_informative_failure(round_failures)
        # 只要这一轮有一条线路是“过一会儿再试可能就好”的失败（例如直连握手抖了一下，
        # 而残留的系统代理已经死了），就再试一轮；不能只看最后试的那条线路。
        retryable = any(d in _RETRYABLE_DETAILS for _, d in round_failures)
        remaining = deadline - time.monotonic()
        if round_index >= int(retries) or not retryable or remaining < 1.0:
            break
        time.sleep(min(0.5 * (2 ** round_index), max(0.0, remaining - 0.5)))
    _record_transport(last_route, detail, attempts, started, False, route_details)
    error = LicenseError(f"无法连接授权服务器：{safe_text(last_err)}", detail_code=detail, transport=True)
    error.route = last_route  # type: ignore[attr-defined]
    raise error


def _post_json(url: str, body: Dict[str, Any],
               timeout: float = DEFAULT_TIMEOUT,
               retries: int = DEFAULT_RETRY,
               *, budget: Optional[float] = None,
               strict_http: bool = False) -> Dict[str, Any]:
    data = json.dumps(body, ensure_ascii=True).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept":       "application/json",
        "User-Agent":   f"{APP_NAME}/{APP_VERSION}",
    }
    return _license_request("POST", url, data, headers, timeout=timeout, retries=retries, budget=budget,
                            strict_http=strict_http)


def _get_json(url: str,
              timeout: float = DEFAULT_TIMEOUT,
              retries: int = DEFAULT_RETRY,
              *, strict_http: bool = False,
              budget: Optional[float] = None,
              follow_redirects: bool = False) -> Dict[str, Any]:
    """读取授权服务的只读状态；异常文本不会直接显示给客户。

    默认不跟随任何跳转；follow_redirects=True 也只跟随同主机跳转。
    strict_http=True 时保留 HTTP 状态（客服自检用），不把错误页当正常响应。
    """
    headers = {
        "Accept": "application/json",
        "User-Agent": f"{APP_NAME}/{APP_VERSION}",
    }
    return _license_request("GET", url, None, headers, timeout=timeout, retries=retries, budget=budget,
                            strict_http=strict_http, allow_same_host_get=follow_redirects)


# ── 持久化激活状态 ──────────────────────────────────────────────────────────
# license.json 的读-改-写都在这把锁里；另存一份 license.json.bak，主文件写坏时用它。
_LICENSE_STATE_LOCK = threading.RLock()
# 30 秒内复用同一次成功的在线校验，避免一次上传里重复校验两三次。
VERIFY_REUSE_SECONDS = 30.0
# 离线宽限放行（连不上授权服务器）的结果复用 45 秒：VPN 把连接黑洞掉时，每次操作
# 都要等满约 15 秒的网络预算；上传预检和开始上传各等一次就是 30 秒。
# 只在传输层失败并且离线宽限有效时才记；服务器明确拒绝会立即清掉。手动“重试”用 force 跳过。
DEGRADED_REUSE_SECONDS = 45.0
_verify_memo: Dict[str, Any] = {}


def _license_backup_file() -> pathlib.Path:
    return LICENSE_FILE.with_name(LICENSE_FILE.name + ".bak")


def _reset_verify_memo() -> None:
    with _LICENSE_STATE_LOCK:
        _verify_memo.clear()


def _read_license_state() -> Dict[str, Any]:
    """读本机激活状态。主文件存在却读不出来时读备份，不当成“未激活”。"""
    with _LICENSE_STATE_LOCK:
        # Windows：杀毒或索引短暂占用主文件时先重试，别当成读不出来。
        windows = platform.system().lower() == "windows"
        data = _windows_read_license_record() if windows else read_json(LICENSE_FILE)
        if isinstance(data, dict) and data:
            return data
        try:
            main_present = LICENSE_FILE.exists() and LICENSE_FILE.stat().st_size > 0
        except OSError:
            main_present = False
        if not main_present:
            return {}
        backup = read_json(_license_backup_file())
        return backup if isinstance(backup, dict) else {}


def current_license_key() -> str:
    return str(_read_license_state().get("license_key") or "").strip().upper()


def save_license(data: Dict[str, Any], *, expected_machine_id: str | None = None,
                 expected_windows_guid: str = "", windows_import_machine_id: str | None = None,
                 expected_license_key: str | None = None) -> None:
    """保存授权记录。机器码探针在锁外完成，Windows 只在读改写 license.json 时持锁。

    ``expected_license_key``：在线验证期间客户若已更换或清除卡密，就不再把旧结果写回。
    """
    windows = platform.system().lower() == "windows"
    guid = _windows_machine_guid() if windows else ""
    if expected_windows_guid and guid != expected_windows_guid:
        raise LicenseError("本机机器码发生变化，请稍后重试。", "legacy_license_machine_mismatch")
    # The same registry identity guarantees continuity between request and
    # save even when an optional CIM lookup times out after a successful reply.
    current_machine_id = expected_machine_id if expected_windows_guid and expected_machine_id else machine_id()
    if expected_machine_id is not None and current_machine_id != expected_machine_id:
        raise LicenseError("本机机器码发生变化，请稍后重试。", "legacy_license_machine_mismatch")
    if windows_import_machine_id is not None:
        if not compat.IS_WINDOWS or not windows_legacy_machine_matches(
                windows_import_machine_id, current_machine_id):
            raise LicenseError("旧版授权绑定的机器与本机不一致。", "legacy_license_machine_mismatch")
        current_machine_id = windows_import_machine_id
    label = machine_label()
    with license_state_lock(), _LICENSE_STATE_LOCK:
        existing = _read_license_state()
        if (expected_license_key is not None
                and str(existing.get("license_key") or "").strip().upper() != expected_license_key):
            raise LicenseError("本机保存的卡密刚刚被更换或清除了，请稍后再试。", "license_state_changed")
        existing.update(data)
        if windows:
            anchor = _windows_machine_anchor(guid, current_machine_id)
            if anchor:
                existing["windows_machine_anchor"] = anchor
        existing["machine_id"]    = current_machine_id
        existing["machine_label"] = label
        existing["saved_at"]      = int(time.time())
        write_json(LICENSE_FILE, existing)
        try:
            write_json(_license_backup_file(), existing)
        except Exception:
            pass  # 备份失败不影响主文件


@_serialized_license_state
def clear_local_license() -> bool:
    """清除本机保存的激活信息（含备份），不向服务器解绑、也不触碰其它用户数据。"""
    with _LICENSE_STATE_LOCK:
        _verify_memo.clear()
        try:
            _license_backup_file().unlink()
        except FileNotFoundError:
            pass
        try:
            LICENSE_FILE.unlink()
            return True
        except FileNotFoundError:
            return False


# ── 离线宽限凭证（防手写 license.json）─────────────────────────────────────
# license.json 在签名包外、客户可改。离线宽限只认带“本机凭证”的记录：每次在线成功，
# 用一把存在 macOS 钥匙串里的本机随机密钥，对（卡密、机器码、成功时间、服务器请求号、
# 服务指纹、见过的最晚时间）算 HMAC。没有这把钥匙、手写或改过的记录一律不放行；
# 时间被调回到见过的最晚时间之前也不放行。钥匙只在在线成功后才创建。
# 局限：同一用户有本机全部权限，这只能挡住“照着源码手写一个文件”这类低成本伪造；
# 真正的授权判断仍在服务器。只在正式 .app 里启用钥匙串；开发环境、测试
# 拿不到钥匙时宽限期不生效（只会更严，不会更松）。
# Windows 没有钥匙串：同样的随机密钥用 DPAPI（当前用户范围）加密后放在授权目录里，
# 只有本机同一 Windows 用户能解开；文件拷到别的电脑或别的用户下都解不开。
_GRACE_KEYCHAIN_SERVICE = "com.fengling.studio.license-grace"
_GRACE_KEYCHAIN_ACCOUNT = "v1"
_GRACE_SEAL_VERSION = "fengling-grace-v1"
_grace_secret_cache: Dict[str, bytes] = {}


def _grace_keychain_enabled() -> bool:
    if platform.system().lower() != "darwin":
        return False
    return ".app/Contents/" in str(pathlib.Path(__file__).resolve())


_GRACE_DPAPI_FILE_NAME = "license_grace.dpapi"
_GRACE_DPAPI_MAX_BYTES = 4096


def _grace_dpapi_enabled() -> bool:
    # 只在真正的 Windows 上启用；在 Mac 上模拟 Windows 分支的测试不会碰到 DPAPI。
    return platform.system().lower() == "windows" and os.name == "nt"


def _grace_dpapi_file() -> pathlib.Path:
    return LICENSE_FILE.with_name(_GRACE_DPAPI_FILE_NAME)


def _dpapi_transform(data: bytes, protect: bool) -> Optional[bytes]:
    """CryptProtectData / CryptUnprotectData（当前用户、禁止弹窗）。失败返回 None。"""
    try:
        import ctypes
        from ctypes import wintypes

        class _Blob(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

        def blob(raw: bytes):
            buffer = ctypes.create_string_buffer(raw, len(raw))
            return _Blob(len(raw), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char))), buffer

        crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)  # type: ignore[attr-defined]
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        function = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
        function.argtypes = [ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.POINTER(_Blob), ctypes.c_void_p,
                             ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob)]
        function.restype = wintypes.BOOL
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree.restype = ctypes.c_void_p
        data_in, _keep_in = blob(data)
        entropy, _keep_entropy = blob(_GRACE_SEAL_VERSION.encode("ascii"))
        data_out = _Blob()
        CRYPTPROTECT_UI_FORBIDDEN = 0x1
        if not function(ctypes.byref(data_in), None, ctypes.byref(entropy), None, None,
                        CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(data_out)):
            return None
        try:
            return ctypes.string_at(data_out.pbData, data_out.cbData)
        finally:
            kernel32.LocalFree(ctypes.cast(data_out.pbData, ctypes.c_void_p))
    except Exception:
        return None


def _grace_secret_windows(create: bool) -> Optional[bytes]:
    path = _grace_dpapi_file()
    for _attempt in range(2):
        try:
            sealed = path.read_bytes()
        except FileNotFoundError:
            sealed = None
        except OSError:
            return None
        if sealed is not None:
            if len(sealed) > _GRACE_DPAPI_MAX_BYTES:
                return None
            secret = _dpapi_transform(sealed, protect=False)
            # 解不开（别的电脑/别的用户拷来的、或被改过）：宽限不生效，也不覆盖原文件。
            return secret if secret and len(secret) == 32 else None
        if not create:
            return None
        secret = os.urandom(32)
        sealed = _dpapi_transform(secret, protect=True)
        if not sealed:
            return None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                                 0o600)
        except FileExistsError:
            continue  # 另一个进程刚建好：回头读它那份
        except OSError:
            return None
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(sealed)
                handle.flush()
                os.fsync(handle.fileno())
        except OSError:
            try:
                path.unlink()
            except OSError:
                pass
            return None
        return secret
    return None


def _grace_secret(create: bool = False) -> Optional[bytes]:
    """读取（必要时创建）本机宽限密钥：Mac 在钥匙串，Windows 用 DPAPI；拿不到返回 None。"""
    with _LICENSE_STATE_LOCK:
        cached = _grace_secret_cache.get("secret")
    if cached:
        return cached
    if _grace_dpapi_enabled():
        secret = _grace_secret_windows(create)
        if secret:
            with _LICENSE_STATE_LOCK:
                _grace_secret_cache["secret"] = secret
        return secret
    if not _grace_keychain_enabled():
        return None
    security = "/usr/bin/security"
    try:
        found = subprocess.run([security, "find-generic-password", "-s", _GRACE_KEYCHAIN_SERVICE,
                                "-a", _GRACE_KEYCHAIN_ACCOUNT, "-w"],
                               capture_output=True, text=True, timeout=10)
    except Exception:
        return None
    value = (found.stdout or "").strip().lower()
    if found.returncode == 0 and re.fullmatch(r"[0-9a-f]{64}", value):
        secret = bytes.fromhex(value)
    elif create and found.returncode == 44:  # errSecItemNotFound：从没建过
        value = os.urandom(32).hex()
        try:
            added = subprocess.run([security, "add-generic-password", "-s", _GRACE_KEYCHAIN_SERVICE,
                                    "-a", _GRACE_KEYCHAIN_ACCOUNT, "-w", value],
                                   capture_output=True, text=True, timeout=10)
        except Exception:
            return None
        if added.returncode != 0:
            return None
        secret = bytes.fromhex(value)
    else:
        return None
    with _LICENSE_STATE_LOCK:
        _grace_secret_cache["secret"] = secret
    return secret


def _grace_mac(secret: bytes, record: Dict[str, Any]) -> str:
    message = json.dumps([
        _GRACE_SEAL_VERSION,
        str(record.get("key") or ""), str(record.get("machineId") or ""),
        int(record.get("lastOnlineOk") or 0), str(record.get("requestId") or ""),
        str(record.get("fingerprint") or ""), int(record.get("seenMax") or 0),
    ], ensure_ascii=True, separators=(",", ":"))
    return hmac.new(secret, message.encode("utf-8"), hashlib.sha256).hexdigest()


def _grace_record(key: str, data: Dict[str, Any], at: int, *,
                  machine: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """在线成功后生成带本机凭证的宽限记录；拿不到钥匙时返回 None（宽限不生效）。"""
    request_id = str(data.get("requestId") or "").strip()[:64] if isinstance(data, dict) else ""
    if not request_id:
        return None
    secret = _grace_secret(create=True)
    if not secret:
        return None
    try:
        mid = machine or machine_id()
    except Exception:
        return None
    record: Dict[str, Any] = {
        "key": key, "machineId": mid, "lastOnlineOk": int(at), "requestId": request_id,
        "fingerprint": str(data.get("serviceFingerprint") or "").strip()[:128], "seenMax": int(at),
    }
    record["seal"] = _grace_mac(secret, record)
    return record


def _grace_record_valid(record: Any, key: str, now: float,
                        current_machine_ids: Optional[set] = None) -> bool:
    if not isinstance(record, dict):
        return False
    secret = _grace_secret(create=False)
    if not secret:
        return False
    try:
        expected = _grace_mac(secret, record)
    except Exception:
        return False
    if not hmac.compare_digest(expected, str(record.get("seal") or "")):
        return False
    if str(record.get("key") or "") != key or not str(record.get("requestId") or ""):
        return False
    fingerprint = _expected_service_fingerprint()
    if fingerprint and fingerprint != "development" and str(record.get("fingerprint") or "") != fingerprint:
        return False
    # 时间被调回到见过的最晚时间之前：不放行（防反复把时钟拨回上次成功之后）。
    if now < int(record.get("seenMax") or 0) - 300:
        return False
    try:
        ids = current_machine_ids if current_machine_ids else {machine_id(), legacy_machine_id()}
        return str(record.get("machineId") or "") in ids
    except Exception:
        return False


def _advance_grace_high_water(key: str, now: float) -> None:
    """离线放行时把“见过的最晚时间”往前推并重新封签。"""
    secret = _grace_secret(create=False)
    if not secret:
        return
    try:
        # Windows 要拿跨进程授权文件锁；锁忙时这次不推进，不影响放行。
        with license_state_lock(), _LICENSE_STATE_LOCK:
            state = _read_license_state()
            record = state.get("grace") if isinstance(state, dict) else None
            if not isinstance(record, dict) or str(record.get("key") or "") != key:
                return
            if int(now) <= int(record.get("seenMax") or 0):
                return
            record = {k: v for k, v in record.items() if k != "seal"}
            record["seenMax"] = int(now)
            record["seal"] = _grace_mac(secret, record)
            state["grace"] = record
            for target in (LICENSE_FILE, _license_backup_file()):
                try:
                    write_json(target, state)
                except Exception:
                    pass
    except LicenseError:
        pass


# 本进程内收到过服务器明确答复“不行”的卡密。写盘失败时也能挡住离线宽限。
_process_rejections: Dict[str, float] = {}


def _record_server_rejection(key: str, code: str) -> None:
    """服务器业务答复 ok:false（作废、过期、换机、不存在……）立即取消这张卡的离线宽限。

    清掉 last_online_ok，并记下 last_rejected_at；即使之后断网，也不能用缓存放行。
    只影响本机已保存的同一张卡密：激活页里试错别的卡密，不会连累已保存的卡。
    """
    key = str(key or "").strip().upper()
    now = int(time.time())
    with _LICENSE_STATE_LOCK:
        _verify_memo.clear()
        _process_rejections[key] = time.time()
    try:
        # Windows 还要拿跨进程的授权文件锁；锁忙时只靠进程内记录，不能盖掉服务器的拒绝。
        with license_state_lock(), _LICENSE_STATE_LOCK:
            state = _read_license_state()
            if not state or str(state.get("license_key") or "").strip().upper() != key:
                return
            state.pop("last_online_ok", None)
            state.pop("last_online_ok_key", None)
            state.pop("grace", None)
            state["last_rejected_at"] = now
            state["last_rejected_code"] = str(code or "")[:64]
            for target in (LICENSE_FILE, _license_backup_file()):
                try:
                    write_json(target, state)
                except Exception:
                    pass  # 进程内记录仍然生效
    except LicenseError:
        pass  # 进程内记录仍然生效


def _clear_server_rejection(key: str) -> None:
    with _LICENSE_STATE_LOCK:
        _process_rejections.pop(str(key or "").strip().upper(), None)


def _remember_verify(key: str, result: "LicenseResult", ttl: float = VERIFY_REUSE_SECONDS) -> None:
    with _LICENSE_STATE_LOCK:
        _verify_memo.clear()
        _verify_memo.update(key=key, path=str(LICENSE_FILE), at=time.monotonic(), result=result, ttl=float(ttl))


def _recent_verify(key: str) -> Optional["LicenseResult"]:
    with _LICENSE_STATE_LOCK:
        ttl = float(_verify_memo.get("ttl") or VERIFY_REUSE_SECONDS)
        if (_verify_memo.get("key") == key and _verify_memo.get("path") == str(LICENSE_FILE)
                and key not in _process_rejections
                and 0 <= time.monotonic() - float(_verify_memo.get("at") or 0) < ttl):
            return _verify_memo.get("result")
    return None


# ── 对外接口 ─────────────────────────────────────────────────────────────────
def _payload(key: str) -> Dict[str, Any]:
    current_machine_id = machine_id()
    body = {
        "license_key":   key,
        "machine_id":    current_machine_id,
        "machine_label": machine_label(),
        "app_version":   APP_VERSION,
    }
    windows = platform.system().lower() == "windows"
    old_machine_id = current_machine_id if windows else legacy_machine_id()
    if not windows and old_machine_id != current_machine_id:
        # The server may atomically migrate an existing binding only when this
        # value exactly matches the already-bound legacy identifier.
        body["legacy_machine_id"] = old_machine_id
        body["machine_id_scheme"] = "mac-v3"
        # 旧版 Mac 机器码依赖多个硬件探针：某次少读一个字段时，
        # 服务器已绑定的旧码会与现场重算值不同。只有本机缓存中同时
        # 保存了“旧机器码 + 最近一次成功校验请求号”时才附带迁移证明。
        # 服务器仍会反查真实成功日志，不会只信客户端字段。
        cached = read_json(LICENSE_FILE)
        if not cached:
            cached = _read_license_state()
        cached_machine = str(cached.get("machine_id") or "").strip().upper()
        proof = cached.get("last_verify") or cached.get("activation") or {}
        proof_request_id = str(proof.get("requestId") or "").strip() if isinstance(proof, dict) else ""
        if (MACHINE_ID_PATTERN.fullmatch(cached_machine or "")
                and cached_machine not in {current_machine_id, old_machine_id}
                and re.fullmatch(r"[A-Za-z0-9_-]{6,64}", proof_request_id or "")
                and bool(proof.get("ok"))):
            body["cached_machine_id"] = cached_machine
            body["migration_request_id"] = proof_request_id
    # 编译时水印 —— 只作诊断用的构建记录，原样随请求发出。它在每个正式包里都是
    # 明文、不是机密（见 build_config.py 文件头），服务端绝不能拿它判断是不是正式包。
    try:
        import build_config as _bc                      # type: ignore
        release = getattr(_bc, "BUILD_RELEASE_ID", "") or ""
        sig     = getattr(_bc, "BUILD_SIGNATURE", "") or ""
        ts      = getattr(_bc, "BUILD_TIMESTAMP", 0) or 0
        if release:
            body["order_id"]        = release    # 服务端字段叫 order_id，复用之
            body["build_signature"] = sig
            body["build_timestamp"] = int(ts)
    except Exception:
        pass
    return body


def activate_license(license_key: str) -> LicenseResult:
    key = normalize_license_key(license_key)
    if not key:
        raise LicenseError("请输入卡密", "bad_request")
    if not looks_like_key(key):
        raise LicenseError("卡密格式错误，请复制后台生成的完整卡密", "bad_request")

    base = license_api_url()
    if not base:
        raise LicenseError("未配置授权服务器地址（license_config.json -> api_url）")

    _preflight_license_service_identity()
    windows = platform.system().lower() == "windows"
    windows_guid = _windows_machine_guid() if windows else ""
    payload = _payload(key)
    data = _post_license("/api/activate", payload)
    if not data.get("ok"):
        code = _server_error_code(data)
        _record_server_rejection(key, code)
        raise LicenseError(
            _license_error_message(code, str(data.get("message") or "")),
            code, str(data.get("requestId") or ""),
        )

    _reset_verify_memo()
    _clear_server_rejection(key)
    now = int(time.time())
    try:
        save_license({
            "license_key":    key,
            "activation":     data,
            "activated_at":   now,
            "last_online_ok": now,
            "last_online_ok_key": key,
            "grace":          _grace_record(key, data, now,
                                            machine=payload["machine_id"] if windows else None),
        }, expected_machine_id=payload["machine_id"] if windows else None,
            expected_windows_guid=windows_guid)
    except (OSError, LicenseError) as exc:
        if not windows or (isinstance(exc, LicenseError)
                           and exc.error_code not in {"license_state_busy", "license_state_unavailable"}):
            raise
        # 服务器已经激活成功，只是本机没写进去：别让客户以为卡密有问题。
        raise LicenseError(
            "卡密已在本机激活成功，但授权记录没能保存到本机（可能被杀毒软件暂时占用）。请等几秒再点一次「激活」。",
            "license_save_failed", str(data.get("requestId") or ""),
        ) from None
    return LicenseResult(True,
                         str(data.get("status") or "active"),
                         str(data.get("message") or "激活成功"),
                         data)


_PLAN_FIELDS = ("plan", "plan_name", "card_type", "expires_at", "days_left", "is_lifetime", "status")


def _plan_summary(lic: Dict[str, Any]) -> Dict[str, Any]:
    """离线时给界面显示会员类型和到期日；只取白名单字段。"""
    source = lic.get("last_verify") or lic.get("activation") or {}
    if not isinstance(source, dict):
        return {}
    return {name: source[name] for name in _PLAN_FIELDS if name in source}


def _offline_cache_valid(lic: Dict[str, Any], key: str, allow_cached_hours: int,
                         current_machine_ids: Optional[set] = None) -> bool:
    """本机在宽限期内对【同一张卡密】有过成功的在线答复，且记录带有效本机凭证，才允许离线放行。

    Windows 传入本次请求已算好的机器码，避免再跑一轮硬件探针。
    """
    if not allow_cached_hours or allow_cached_hours <= 0:
        return False
    record = lic.get("grace")
    if not _grace_record_valid(record, key, time.time(), current_machine_ids):
        return False
    try:
        last_ok = int(record.get("lastOnlineOk") or 0)
    except Exception:
        return False
    if not last_ok:
        return False
    # 服务器在这次成功之后明确拒绝过：宽限作废，直到下一次在线成功。
    try:
        rejected_at = int(lic.get("last_rejected_at") or 0)
    except Exception:
        rejected_at = 0
    if rejected_at and rejected_at >= last_ok:
        return False
    with _LICENSE_STATE_LOCK:
        if key in _process_rejections:
            return False
    age = time.time() - last_ok
    # 时钟被调回到上次成功之前也不放行。
    if age < -300 or age >= allow_cached_hours * 3600:
        return False
    ok_key = str(lic.get("last_online_ok_key") or lic.get("license_key") or "").strip().upper()
    if ok_key != key:
        return False
    try:
        ids = current_machine_ids if current_machine_ids else {machine_id(), legacy_machine_id()}
        return lic.get("machine_id") in ids
    except Exception:
        return False


def verify_license(allow_cached_hours: Optional[int] = None, *, force: bool = False) -> LicenseResult:
    """在线校验；可选 allow_cached_hours 内的离线缓存。
    缓存放行的前提是：本机历史上至少**成功在线校验过一次**。
    force=True 时不复用最近的结果（客户手动点“重试”）。
    """
    lic = _read_license_state()
    key = str(lic.get("license_key") or "").strip().upper()
    if not key:
        raise LicenseError("尚未输入卡密")
    if not looks_like_key(key):
        raise LicenseError("已保存的卡密格式无效")
    if allow_cached_hours is None and not force:
        recent = _recent_verify(key)
        if recent is not None:
            return recent

    if allow_cached_hours is None:
        allow_cached_hours = offline_cache_hours()
    else:
        # CLI/调用方同样不能扩大产品固定的离线窗口。
        allow_cached_hours = max(0, min(MAX_OFFLINE_CACHE_HOURS, int(allow_cached_hours)))

    base = license_api_url()
    if not base:
        raise LicenseError("未配置授权服务器地址（license_config.json -> api_url）")

    windows = platform.system().lower() == "windows"
    windows_guid = _windows_machine_guid() if windows else ""
    payload = _payload(key)
    try:
        data = _post_license("/api/verify", payload)
    except LicenseError as e:
        # 只有传输层失败才看缓存；服务器明确拒绝在下面处理，永远不走缓存。
        if is_transport_failure(e) and _offline_cache_valid(
                lic, key, allow_cached_hours,
                current_machine_ids={payload["machine_id"]} if windows else None):
            _advance_grace_high_water(key, time.time())
            cached = LicenseResult(True, "cached",
                                   f"离线缓存有效（{allow_cached_hours} 小时内）",
                                   {"reason": str(e), "detailCode": e.detail_code,
                                    "lastOnlineOk": int(lic.get("last_online_ok") or 0),
                                    "lastVerify": _plan_summary(lic)})
            _remember_verify(key, cached, DEGRADED_REUSE_SECONDS)
            return cached
        raise

    if not data.get("ok"):
        # 服务端明确说不行（吊销/过期/换机器）→ 不允许缓存覆盖，并立即作废离线宽限
        code = _server_error_code(data)
        _record_server_rejection(key, code)
        raise LicenseError(
            _license_error_message(code, str(data.get("message") or "")),
            code, str(data.get("requestId") or ""),
        )

    _clear_server_rejection(key)
    now = int(time.time())
    try:
        save_license({
            "license_key":    key,
            "last_verify":    data,
            "last_online_ok": now,
            "last_online_ok_key": key,
            "grace":          _grace_record(key, data, now,
                                            machine=payload["machine_id"] if windows else None),
        }, expected_machine_id=payload["machine_id"] if windows else None,
            expected_windows_guid=windows_guid,
            expected_license_key=key if windows else None)
    except OSError:
        # 服务器已确认有效；只是这次没能刷新本机记录，不能因此拦住客户。
        if not windows:
            raise
    except LicenseError as exc:
        # 别的窗口或继承旧版卡密正占着授权文件（等锁超时、锁文件打不开）：同上，
        # 只是没刷新本机记录。卡密在验证期间被更换或清除（license_state_changed）照旧报。
        if not windows or exc.error_code not in {"license_state_busy", "license_state_unavailable"}:
            raise
    result = LicenseResult(True,
                           str(data.get("status") or "active"),
                           str(data.get("message") or "密钥有效"),
                           data)
    _remember_verify(key, result)
    return result


def recent_parent_verification(max_age_seconds: int = 120) -> Optional[LicenseResult]:
    """Windows 上传子进程：主进程刚在线验证成功时直接沿用，不再自己验证一遍。

    只认本机刚写下的“在线验证成功”记录（服务器拒绝从不会写入），且机器码仍是
    这台电脑；任何一项对不上就返回 None，由调用方照常在线验证。
    注意：机器码核对依赖本机记录里的 MachineGuid 锚点，只能挡住无意中拷过来的
    license.json，挡不住有人故意在目标电脑上重算锚点；真正的一机一码靠服务器绑定。
    """
    if platform.system().lower() != "windows":
        return None
    try:
        record = _windows_read_license_record()
        key = str(record.get("license_key") or "").strip().upper()
        proof = record.get("last_verify")
        last_ok = int(record.get("last_online_ok") or 0)
        age = time.time() - last_ok
        expected = _expected_service_fingerprint()
        if (not looks_like_key(key) or not isinstance(proof, dict) or proof.get("ok") is not True
                or (expected and expected != "development" and proof.get("serviceFingerprint") != expected)
                or not 0 <= age <= max_age_seconds + 5):
            return None
        if record.get("machine_id") != machine_id():
            return None
    except (LicenseError, ValueError, TypeError, OSError):
        return None
    return LicenseResult(True, "recent", "沿用主程序刚完成的在线验证", {})


def status_text() -> str:
    try:
        mid = machine_id()
    except LicenseError:
        mid = "读取中"
    key = current_license_key()
    if key:
        return f"机器码：{mid}；已保存卡密：{key[:8]}…"
    return f"机器码：{mid}；未激活"


# ── CLI ──────────────────────────────────────────────────────────────────────
def _cli_main() -> int:
    import argparse
    parser = argparse.ArgumentParser(description="Studio license helper")
    parser.add_argument("--machine-id",  action="store_true")
    parser.add_argument("--status",      action="store_true")
    parser.add_argument("--activate",    metavar="KEY")
    parser.add_argument("--verify",      action="store_true")
    parser.add_argument("--offline-hours", type=int, default=None,
                        help="允许的离线缓存小时数（仅 --verify 有效）")
    parser.add_argument("--json",        action="store_true")
    args = parser.parse_args()

    def safe_machine_id() -> str:
        try:
            return machine_id()
        except LicenseError:
            return ""

    if args.machine_id:
        print(safe_machine_id())
        return 0
    if args.status:
        data = {
            "machine_id":    safe_machine_id(),
            "machine_label": machine_label(),
            "license_key":   current_license_key(),
            "api_url":       license_api_url(),
            "offline_hours": offline_cache_hours(),
            "status_text":   status_text(),
        }
        print_json(data)
        return 0

    try:
        if args.activate:
            res = activate_license(args.activate)
        elif args.verify:
            res = verify_license(allow_cached_hours=args.offline_hours)
        else:
            parser.print_help()
            return 2
        print_json({
            "ok": True, "status": res.status, "message": res.message,
            "data": res.data, "machine_id": safe_machine_id()
        })
        return 0
    except Exception as e:
        print_json({"ok": False, "message": safe_text(e, "授权检查失败"),
                    "machine_id": safe_machine_id()})
        return 1


if __name__ == "__main__":
    raise SystemExit(_cli_main())
