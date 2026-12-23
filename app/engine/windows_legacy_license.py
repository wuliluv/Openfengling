"""Validate and keep a same-edition Windows license from a selected folder."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import threading
import time

import license_client
import platform_compat as compat


MAX_LICENSE_BYTES = 64 * 1024

# 默认位置的旧记录本身有问题（坏文件、别的发行版、别的电脑、服务器不认）时，
# 客户真正可用的 4.3 数据可能在自定义文件夹里：报错后仍要让他手动选文件夹。
# 网络、机器码读取、本机授权忙或已有卡密这类问题换文件夹也没用，不给这条路。
MANUAL_FALLBACK_CODES = frozenset({
    "legacy_license_not_found",
    "legacy_license_invalid_file",
    "legacy_license_issuer_mismatch",
    "legacy_license_machine_mismatch",
    "legacy_license_not_verified",
    "legacy_license_file_unavailable",
    "legacy_license_unsafe_path",
})


def _is_reparse_point(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _directory_chain(folder: Path) -> tuple[tuple[int, int], ...]:
    identities = []
    for directory in (*reversed(folder.parents), folder):
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or _is_reparse_point(info):
            raise license_client.LicenseError("请选择本机的普通文件夹。", "legacy_license_unsafe_path")
        identities.append((info.st_dev, info.st_ino))
    return tuple(identities)


def _is_mapped_network_drive(folder: Path) -> bool:
    from ctypes import windll

    return windll.kernel32.GetDriveTypeW(str(folder.anchor)) == 4


def _file_identity(info: os.stat_result) -> tuple[int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _read_candidate(folder: Path) -> dict:
    if (not folder.is_absolute() or not re.fullmatch(r"[A-Za-z]:", folder.drive)
            or ".." in folder.parts or _is_mapped_network_drive(folder)):
        raise license_client.LicenseError("请选择本机的旧版数据文件夹。", "legacy_license_unsafe_path")
    try:
        identities = _directory_chain(folder)
        path = folder / "license.json"
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or _is_reparse_point(info):
            raise license_client.LicenseError("旧版授权文件的位置不安全。", "legacy_license_unsafe_path")
        descriptor = compat.os_open(path, os.O_RDONLY | compat.O_NOFOLLOW | compat.O_NONBLOCK)
        try:
            opened = os.fstat(descriptor)
            if (_file_identity(info) != _file_identity(opened)
                    or _directory_chain(folder) != identities
                    or not stat.S_ISREG(opened.st_mode) or _is_reparse_point(opened)):
                raise license_client.LicenseError("旧版授权文件已发生变化，请重新选择。", "legacy_license_unsafe_path")
            if opened.st_size > MAX_LICENSE_BYTES:
                raise license_client.LicenseError("旧版授权文件格式无效。", "legacy_license_invalid_file")
            before_change = compat.file_change_time(opened, fd=descriptor)
            with os.fdopen(descriptor, "rb", closefd=False) as file:
                raw = file.read(MAX_LICENSE_BYTES + 1)
            after = os.fstat(descriptor)
            current = path.lstat()
            if (_file_identity(opened) != _file_identity(after)
                    or _file_identity(after) != _file_identity(current)
                    or _is_reparse_point(current)
                    or compat.file_change_time(after, fd=descriptor) != before_change
                    or _directory_chain(folder) != identities):
                raise license_client.LicenseError("旧版授权文件在读取时发生变化，请关闭旧版后重试。", "legacy_license_unsafe_path")
        finally:
            os.close(descriptor)
    except FileNotFoundError:
        raise license_client.LicenseError("所选文件夹没有旧版授权文件。", "legacy_license_not_found") from None
    except OSError:
        raise license_client.LicenseError("无法读取旧版授权文件。", "legacy_license_file_unavailable") from None
    try:
        if len(raw) <= MAX_LICENSE_BYTES:
            record = json.loads(raw.decode("utf-8-sig"))
            if isinstance(record, dict):
                return record
    except (UnicodeError, ValueError, RecursionError):
        pass
    raise license_client.LicenseError("旧版授权文件格式无效。", "legacy_license_invalid_file")


def _ensure_current_license_empty() -> None:
    issue = "无法确认本机授权状态，请联系支持。"
    try:
        info = license_client.LICENSE_FILE.lstat()
        if (not stat.S_ISREG(info.st_mode)
                or _is_reparse_point(info) or info.st_size > MAX_LICENSE_BYTES):
            raise license_client.LicenseError(issue, "license_state_unavailable")
        has_key = bool(license_client.current_license_key())
    except FileNotFoundError:
        return
    except (ValueError, TypeError, AttributeError, OSError):
        raise license_client.LicenseError(issue, "license_state_unavailable") from None
    if has_key:
        raise license_client.LicenseError("此版本已保存卡密，已保留当前授权。", "legacy_license_already_saved")
    raise license_client.LicenseError(issue, "license_state_unavailable")


def _issuer_proof(record: dict):
    """4.3 只在每次启动验证成功后写 last_verify；刚激活、还没重启过的只有 activation。"""
    proof = record.get("last_verify")
    if isinstance(proof, dict) and proof.get("ok") is True:
        return proof
    return record.get("activation")


def default_legacy_folders() -> list[Path]:
    """旧版默认把 license.json 放在安装目录或“文档”目录里；返回本机确实存在记录的位置。"""
    if not compat.IS_WINDOWS:
        return []
    local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    profile = os.environ.get("USERPROFILE") or str(Path.home())
    roots = [Path(local) / "Programs" / "风聆Studio 4.3", Path(local) / "Programs" / "风聆Studio"]
    for variable in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"):
        base = os.environ.get(variable)
        if base:
            roots += [Path(base) / "风聆Studio 4.3", Path(base) / "风聆Studio"]
    roots.append(Path(profile) / "Documents" / license_client.APP_NAME)
    try:
        current = license_client.LICENSE_FILE.parent.resolve()
    except OSError:
        current = license_client.LICENSE_FILE.parent
    found: list[Path] = []
    for folder in roots:
        try:
            if folder.resolve() == current or folder in found:
                continue
            if (folder / "license.json").is_file():
                found.append(folder)
        except OSError:
            continue
    return found


def import_default_legacy_license() -> license_client.LicenseResult:
    """一键继承：依次尝试默认位置的旧版卡密，第一个在线验证通过的就保存。

    只有这一份旧记录本身的问题（MANUAL_FALLBACK_CODES）才接着试下一个位置；
    网络不通、机器码读不到、本机已有卡密或授权文件忙，换哪个位置都一样，立即停下，
    免得每个位置各等一轮网络超时，把界面那头的等待拖过上限。
    """
    folders = default_legacy_folders()
    if not folders:
        raise license_client.LicenseError("没有在默认位置找到旧版卡密。", "legacy_license_not_found")
    first_error = None
    for folder in folders:
        try:
            return import_license(folder)
        except license_client.LicenseError as exc:
            if exc.error_code not in MANUAL_FALLBACK_CODES:
                raise
            if first_error is None or first_error.error_code in {
                    "legacy_license_not_found", "legacy_license_invalid_file", "legacy_license_issuer_mismatch"}:
                first_error = exc
    raise first_error


# 同一进程里同时点两次「继承」（或一键继承和手选文件夹撞上）时只让一个去联网验证：
# 授权文件锁已经不再包住联网，没有这把锁两个都会先通过“本机还没卡密”的检查、各验一次。
# 只挡导入和导入，不挡上传、下载的验证。等不到就报可重试的“正在保存”。
_IMPORT_LOCK = threading.Lock()
_IMPORT_LOCK_WAIT_SECONDS = 30.0  # 加上一次完整导入，仍在界面 150 秒等待之内


def import_license(folder: Path) -> license_client.LicenseResult:
    """Verify the old key online before writing any current license state."""
    if not compat.IS_WINDOWS:
        raise license_client.LicenseError("此功能只用于 Windows 旧版。", "legacy_license_windows_only")
    if not _IMPORT_LOCK.acquire(timeout=_IMPORT_LOCK_WAIT_SECONDS):
        raise license_client.LicenseError("另一个旧版卡密导入还没结束，请稍后重试。", "license_state_busy")
    try:
        return _import_license_locked(folder)
    finally:
        _IMPORT_LOCK.release()


def _import_license_locked(folder: Path) -> license_client.LicenseResult:
    if not compat.IS_WINDOWS:
        raise license_client.LicenseError("此功能只用于 Windows 旧版。", "legacy_license_windows_only")
    expected = license_client._expected_service_fingerprint()
    current_service = license_client.license_api_url()
    if (not re.fullmatch(r"[a-f0-9]{32}", expected)
            or hashlib.sha256(current_service.encode("utf-8")).hexdigest()[:32] != expected):
        raise license_client.LicenseError("无法确认当前发行版的授权服务。", "legacy_license_issuer_mismatch")

    # 授权文件锁只包住读写本机 license.json；读旧文件、机器码探针和联网验证都在锁外，
    # 别让另一个窗口或上传子进程的验证排队等它。
    with license_client.license_state_lock():
        _ensure_current_license_empty()
    record = _read_candidate(Path(folder))
    proof = _issuer_proof(record)
    if (not isinstance(proof, dict) or proof.get("ok") is not True
            or proof.get("serviceFingerprint") != expected):
        raise license_client.LicenseError("无法确认旧版授权属于当前发行版。", "legacy_license_issuer_mismatch")
    key = record.get("license_key")
    if not isinstance(key, str) or not license_client.looks_like_key(key):
        raise license_client.LicenseError("旧版授权文件中的卡密格式无效。", "legacy_license_invalid_file")
    guid = license_client._windows_machine_guid()
    payload = license_client._payload(key.strip().upper())
    machine = payload.get("machine_id")
    saved_machine = record.get("machine_id")
    if (not isinstance(machine, str) or not license_client.MACHINE_ID_PATTERN.fullmatch(machine)
            or not isinstance(saved_machine, str)
            or not license_client.windows_legacy_machine_matches(saved_machine, machine)
            or "legacy_machine_id" in payload):
        raise license_client.LicenseError("旧版授权绑定的机器与本机不一致。", "legacy_license_machine_mismatch")
    payload["machine_id"] = saved_machine
    verified = license_client._post_license("/api/verify", payload)
    if verified.get("ok") is not True or verified.get("serviceFingerprint") != expected:
        raise license_client.LicenseError("授权服务未确认旧版卡密可在本机使用。", "legacy_license_not_verified")
    with license_client.license_state_lock():
        # 先认“别的窗口已经存好了”，再复核机器码：machine_id() 会优先复用本机已存记录里的
        # 机器码，若先复核，另一个进程刚存好的旧版机器码会被误报成“机器码变化”。
        _ensure_current_license_empty()
        # 联网期间本机机器码不能变：再取一次（进程内已缓存，不会重跑探针）和请求时的比对。
        # 保存时还会核对 MachineGuid；这里补上的是整串机器码，和 5.0.0 持锁时的保护一致。
        if license_client.machine_id() != machine:
            raise license_client.LicenseError("本机机器码发生变化，请稍后重试。", "legacy_license_machine_mismatch")
        try:
            license_client.save_license({
                "license_key": key.strip().upper(),
                "last_verify": verified,
                "last_online_ok": int(time.time()),
            }, expected_machine_id=machine, expected_windows_guid=guid,
                windows_import_machine_id=saved_machine)
        except OSError:
            raise license_client.LicenseError("无法保存本机授权，请检查目录权限后重试。", "license_state_unavailable") from None
    return license_client.LicenseResult(True, "active", "已导入旧版卡密并通过在线验证。", {})
