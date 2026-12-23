#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""风聆Studio 的 macOS 原位自动更新器。

职责边界：
1. 只接受 HTTPS（测试时允许 localhost HTTP）的更新包；
2. 下载后强制核对 SHA256、Bundle ID、版本、芯片架构、Developer ID 团队和 Gatekeeper；
3. 在 App 退出后由系统自带 zsh helper 原位替换；
4. 替换失败时恢复旧 App，再重新打开旧版。

用户数据位于 channel_config 指定的当前分发系列目录，不在 .app 内，
所以原位替换不会清除当前系列的卡密、Suno 登录或上传历史。
"""
from __future__ import annotations

import platform_compat as compat
import hashlib
import errno
import json
import os
import plistlib
import re
import shutil
import stat
import struct
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

try:
    import channel_config
except Exception:
    channel_config = None  # type: ignore

APP_BUNDLE_ID = (
    channel_config.BUNDLE_ID
    if channel_config is not None
    else "com.fengling.studio.uploader"
)
DEVELOPER_TEAM_ID = "7UP4ARBZP6"
MAX_PACKAGE_BYTES = 512 * 1024 * 1024


class UpdateError(RuntimeError):
    pass


def _read_regular_text(path: Path, limit: int, *, tail: bool = False) -> str:
    """Bounded diagnostic reads only; never follow a final symlink or block on a FIFO."""
    fd = compat.os_open(path, os.O_RDONLY | compat.O_NOFOLLOW | compat.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("not a regular diagnostic file")
        if tail:
            stream.seek(max(0, info.st_size - limit))
        elif info.st_size > limit:
            raise ValueError("diagnostic record too large")
        return stream.read(limit).decode("utf-8", "replace")


def read_recovery_state(data_root: Path, *, include_log: bool = False) -> dict[str, Any]:
    """Expose the durable stop marker without clearing it or claiming recovery succeeded."""
    root = Path(data_root) / "updater"
    marker = root / "restart-intent.json.recovery"
    try:
        marker.lstat()
    except FileNotFoundError:
        return {"pending": False}
    except OSError:
        # An unreadable recovery record must not become a healthy status.
        pass
    result: dict[str, Any] = {"pending": True, "recordReadable": False,
                              "backupPath": "", "backupPresent": False, "failedNewPresent": False}
    try:
        if root.is_symlink():
            return result
        value = _read_regular_text(marker, 4096).strip()
        backup = Path(value)
        if (not backup.is_absolute() or ".." in backup.parts
                or any(ord(char) < 32 for char in value)
                or not re.fullmatch(r"\.风聆Studio\.backup\.[0-9]+", backup.name)):
            raise ValueError("invalid recovery path")
        failed_new = Path(value + ".failed-new")
        # Known /Applications locations are useful to support; arbitrary user
        # directories are never copied into public status or diagnostic payloads.
        safe_parent = "/Applications" if backup.parent == Path("/Applications") else "<应用目录>"
        result.update(recordReadable=True, backupPath=f"{safe_parent}/{backup.name}",
                      backupPresent=backup.is_dir() and not backup.is_symlink(),
                      failedNewPresent=failed_new.is_dir() and not failed_new.is_symlink())
    except (OSError, ValueError):
        pass
    if include_log:
        result["installLogTail"] = []
        # Keep only known event text, never arbitrary shell output, credentials,
        # account names or paths that may have entered an old install.log.
        events = (
            "自动更新开始", "新版启动自检失败，正在自动恢复原版本",
            "新版进程仍在运行，为保护文件已停止回滚", "更新恢复尚未完成，已保留应用和原版备份",
            "存在未完成的更新恢复，保留全部副本并停止覆盖",
            "原版本已恢复，但未能自动打开，请从应用程序打开",
            "自动更新失败或用户取消授权，重新打开当前版本",
            "普通权限替换失败，申请 macOS 管理员授权",
            "原版本已恢复，但本次失败新包未能清理",
        )
        try:
            logs = []
            for child in root.iterdir():
                if (re.fullmatch(r"v[^/]{1,64}-[A-Za-z0-9_]{6,}", child.name)
                        and not child.is_symlink() and child.is_dir()):
                    path = child / "install.log"
                    try:
                        info = path.lstat()
                    except OSError:
                        continue
                    if stat.S_ISREG(info.st_mode):
                        logs.append((info.st_mtime, path))
            if logs:
                text = _read_regular_text(max(logs)[1], 16384, tail=True)
                for line in text.splitlines()[-30:]:
                    match = re.match(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) (.*)$", line)
                    if match:
                        event = next((event for event in events if match[2] == event
                                      or match[2].startswith(event + "：")), None)
                        if event:
                            result["installLogTail"].append(f"{match[1]} {event}")
                result["installLogTail"] = result["installLogTail"][-8:]
        except (OSError, ValueError):
            pass
    return result


def _run(args: list[str], timeout: int = 120) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise UpdateError(f"系统校验超时：{Path(args[0]).name}") from exc


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def normalize_sha256(value: str) -> str:
    result = re.sub(r"[^0-9A-Fa-f]", "", str(value or "")).upper()
    if len(result) != 64:
        raise UpdateError("更新服务器没有提供有效的文件校验值，已停止更新。")
    return result


def current_app_bundle(module_path: Optional[Path] = None) -> Optional[Path]:
    """从 Resources/engine/auto_updater.py 向上寻找当前 .app。开发环境返回 None。"""
    probe = (module_path or Path(__file__)).resolve()
    for parent in (probe, *probe.parents):
        if parent.suffix.lower() == ".app" and parent.is_dir():
            return parent
    return None


def install_target_for(current_app: Path) -> Path:
    """从 DMG 里直接运行时安装到 /Applications；其余情况覆盖当前正在运行的 App。"""
    resolved = current_app.resolve()
    if str(resolved).startswith("/Volumes/"):
        return Path("/Applications") / current_app.name
    return current_app


def bundle_info(app: Path) -> dict[str, Any]:
    info_path = app / "Contents" / "Info.plist"
    try:
        with info_path.open("rb") as f:
            info = plistlib.load(f)
    except Exception as exc:
        raise UpdateError("更新包内缺少可读取的 App 信息。") from exc
    return info if isinstance(info, dict) else {}


def bundle_version(app: Path) -> str:
    info = bundle_info(app)
    return str(info.get("CFBundleShortVersionString") or info.get("CFBundleVersion") or "").strip()


def bundle_identifier(app: Path) -> str:
    return str(bundle_info(app).get("CFBundleIdentifier") or "").strip()


# ── [2026-07-19 lipo修复] 纯 Python 解析 Mach-O 架构 ─────────────────────────
# 背景：未装 Xcode 命令行工具的 macOS 上，/usr/bin/lipo 只是占位 stub，
# 一执行就弹"安装命令行开发者工具"窗口且校验失败——M5 新机客户实测因此
# 自动更新被拒（"无法确认更新包的芯片架构"）。普通客户大多没装开发工具，
# 所以架构探测必须先走纯 Python 解析，lipo 只在解析失败时兜底。
_FAT_MAGICS = (0xCAFEBABE, 0xCAFEBABF)                  # fat / fat64（永远大端）
_THIN_MAGICS_BE = (0xFEEDFACE, 0xFEEDFACF)              # thin 32/64（大端读取值）
_THIN_MAGICS_LE = (0xCEFAEDFE, 0xCFFAEDFE)              # 同上常量的大端读取值=小端文件
_CPU_TYPE_NAMES = {0x01000007: "x86_64", 0x0100000C: "arm64"}


def _mach_o_arches(path: Path) -> set[str]:
    """读 Mach-O 头自行判断架构集合；解析不了返回空集合（调用方再兜底 lipo）。"""
    try:
        with path.open("rb") as f:
            magic_raw = f.read(4)
            if len(magic_raw) < 4:
                return set()
            magic_be = struct.unpack(">I", magic_raw)[0]
            if magic_be in _FAT_MAGICS:
                nfat_raw = f.read(4)
                if len(nfat_raw) < 4:
                    return set()
                nfat = struct.unpack(">I", nfat_raw)[0]
                entry_size = 32 if magic_be == 0xCAFEBABF else 20
                arches: set[str] = set()
                for _ in range(min(nfat, 32)):  # 防御异常 nfat
                    entry = f.read(entry_size)
                    if len(entry) < entry_size:
                        break
                    cputype = struct.unpack(">I", entry[:4])[0]
                    name = _CPU_TYPE_NAMES.get(cputype)
                    if name:
                        arches.add(name)
                return arches
            if magic_be in _THIN_MAGICS_BE:
                endian = ">"
            elif magic_be in _THIN_MAGICS_LE:
                endian = "<"
            else:
                return set()
            cpu_raw = f.read(4)
            if len(cpu_raw) < 4:
                return set()
            cputype = struct.unpack(f"{endian}I", cpu_raw)[0]
            name = _CPU_TYPE_NAMES.get(cputype)
            return {name} if name else set()
    except OSError:
        return set()


def _app_runtime_arches(app: Path) -> set[str]:
    runtime = app / "Contents" / "Resources" / "python" / "bin" / "python3"
    if not runtime.exists():
        raise UpdateError("更新包缺少运行组件。")
    # [2026-07-19 lipo修复] 先纯 Python 解析；只有解析失败才尝试 lipo（CLT stub 风险）
    arches = _mach_o_arches(runtime)
    if arches:
        return arches
    proc = _run(["/usr/bin/lipo", "-archs", str(runtime)], timeout=30)
    if proc.returncode != 0:
        raise UpdateError("无法确认更新包的芯片架构。")
    return {part.strip().lower() for part in proc.stdout.split() if part.strip()}


def verify_update_app(
    app: Path,
    expected_version: str,
    expected_arch: str,
    expected_bundle_id: str = APP_BUNDLE_ID,
    expected_team_id: str = DEVELOPER_TEAM_ID,
    verify_signature: bool = True,
) -> dict[str, Any]:
    if not app.is_dir() or app.suffix.lower() != ".app":
        raise UpdateError("更新包里没有找到风聆Studio。")
    actual_bundle_id = bundle_identifier(app)
    if actual_bundle_id != expected_bundle_id:
        raise UpdateError("更新包的软件身份不匹配，已停止安装。")
    actual_version = bundle_version(app)
    if actual_version != str(expected_version).strip():
        raise UpdateError(f"更新包版本不匹配（收到 {actual_version or '未知版本'}）。")
    expected_arch = str(expected_arch or "").strip().lower()
    arches = _app_runtime_arches(app)
    if expected_arch not in arches:
        raise UpdateError("更新包芯片架构不匹配，已停止安装。")

    if verify_signature:
        # 2.8.1：旧款 Mac、macOS 12 首次校验要联网核对，原来的 120/60 秒偶尔不够，放宽到 300/180 秒。
        verify = _run(["/usr/bin/codesign", "--verify", "--deep", "--strict", "--verbose=2", str(app)], timeout=300)
        if verify.returncode != 0:
            raise UpdateError("更新包的苹果签名校验失败，已停止安装。")
        details = _run(["/usr/bin/codesign", "-dv", "--verbose=4", str(app)], timeout=30)
        signature_text = details.stdout + "\n" + details.stderr
        if f"TeamIdentifier={expected_team_id}" not in signature_text:
            raise UpdateError("更新包不是官方签名版本，已停止安装。")
        gatekeeper = _run(["/usr/sbin/spctl", "--assess", "--type", "execute", "--verbose=2", str(app)], timeout=180)
        if gatekeeper.returncode != 0:
            raise UpdateError("更新包未通过 macOS 安全验证，已停止安装。")

    return {
        "bundleId": actual_bundle_id,
        "version": actual_version,
        "arch": expected_arch,
        "arches": sorted(arches),
    }


def _allowed_download_url(url: str) -> bool:
    parsed = urllib.parse.urlparse(str(url or ""))
    if parsed.scheme == "https" and bool(parsed.netloc):
        return True
    return parsed.scheme == "http" and (parsed.hostname or "").lower() in {"127.0.0.1", "localhost", "::1"}


def _request_safe_url(url: str) -> str:
    """urllib 的 HTTP 请求行必须是 ASCII；保留已有转义并编码中文/空格路径。"""
    parsed = urllib.parse.urlsplit(str(url or ""))
    path = urllib.parse.quote(urllib.parse.unquote(parsed.path), safe="/:@")
    query = urllib.parse.quote(urllib.parse.unquote(parsed.query), safe="=&%/:@,+")
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, query, parsed.fragment))


def download_package(
    url: str,
    destination: Path,
    expected_sha256: str,
    progress: Optional[Callable[[int, int], None]] = None,
    timeout: int = 45,
    *,
    cancel_event: Optional[threading.Event] = None,
    state: Optional[Callable[[str], None]] = None,
    attempts: int = 3,
) -> dict[str, Any]:
    if not _allowed_download_url(url):
        raise UpdateError("更新下载地址不安全，已停止更新。")
    expected = normalize_sha256(expected_sha256)
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_suffix(destination.suffix + ".part")
    metadata = partial.with_suffix(partial.suffix + ".json")
    if any(path.is_symlink() for path in (destination, partial, metadata)):
        raise UpdateError("更新缓存位置异常，请重新打开软件后重试。")
    identity = hashlib.sha256((url + "\n" + expected).encode()).hexdigest()
    saved = {}
    try:
        if metadata.stat().st_size <= 4096:
            saved = json.loads(metadata.read_text())
    except (OSError, ValueError):
        pass
    if not isinstance(saved, dict):
        saved = {}
    etag = str(saved.get("etag") or "") if saved.get("identity") == identity else ""
    try:
        total = int(saved.get("total") or 0) if etag else 0
    except (ValueError, TypeError, OverflowError):
        total, etag = 0, ""
    downloaded = partial.stat().st_size if partial.exists() else 0
    if not etag or not (0 < downloaded <= total <= MAX_PACKAGE_BYTES):
        partial.unlink(missing_ok=True)
        downloaded, total, etag = 0, 0, ""
    cancel = cancel_event or threading.Event()
    deadline = time.monotonic() + 1800
    for attempt in range(max(1, min(int(attempts), 5))):
        if cancel.is_set():
            raise UpdateError("已取消更新下载，当前版本未改动；再次更新可继续下载。")
        headers = {"Accept": "application/octet-stream", "Accept-Encoding": "identity",
                   "User-Agent": "FenglingStudio-AutoUpdater/2"}
        offset = downloaded if etag else 0
        if offset:
            headers.update({"Range": f"bytes={offset}-", "If-Range": etag})
        retry_delay = min(2 ** attempt, 8)
        try:
            if offset == total and offset and sha256_file(partial) == expected:
                break
            request = urllib.request.Request(_request_safe_url(url), headers=headers, method="GET")
            with urllib.request.urlopen(request, timeout=min(timeout, 15)) as response:
                final_url = response.geturl()
                if not _allowed_download_url(final_url) or (url.startswith("https:") and not final_url.startswith("https:")):
                    raise UpdateError("更新下载发生了不安全的跳转，已停止下载。")
                received_etag = str(response.headers.get("ETag") or "")
                strong = bool(re.fullmatch(r'"[^"\r\n]{1,512}"', received_etag))
                length = int(response.headers.get("Content-Length") or 0)
                status = response.status
                if status == 206:
                    match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("Content-Range", ""))
                    if (not offset or not match or not strong or received_etag != etag
                            or int(match[1]) != offset or int(match[3]) != total
                            or int(match[2]) != total - 1 or length != total - offset):
                        raise UpdateError("更新包续传校验失败，请重试更新，当前版本未改动。")
                elif status == 200:
                    downloaded, offset, total = 0, 0, length
                    etag = received_etag if strong and total else ""
                else:
                    raise UpdateError("更新服务器返回了无效的文件响应，请稍后重试。")
                if total < 0 or total > MAX_PACKAGE_BYTES or length < 0:
                    raise UpdateError("更新包体积异常，已停止下载。")
                if response.headers.get("Content-Encoding", "identity") != "identity":
                    raise UpdateError("更新包传输格式异常，已停止下载。")
                fd = os.open(partial, os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
                             | (os.O_APPEND if offset else os.O_TRUNC), 0o600)
                with os.fdopen(fd, "ab" if offset else "wb") as out:
                    os.chmod(partial, 0o600)
                    with metadata.open("w") as record:
                        os.chmod(metadata, 0o600)
                        json.dump({"identity": identity, "etag": etag, "total": total}, record)
                    if state:
                        state("正在继续下载更新" if offset else "正在下载更新")
                    while True:
                        if cancel.is_set():
                            raise InterruptedError("cancelled")
                        if time.monotonic() > deadline:
                            raise TimeoutError("download budget")
                        block = response.read1(64 * 1024)
                        if not block:
                            break
                        downloaded += len(block)
                        if downloaded > MAX_PACKAGE_BYTES or (total and downloaded > total):
                            raise UpdateError("更新包体积异常，已停止下载。")
                        out.write(block)
                        if progress:
                            progress(downloaded, total)
                    out.flush()
                    os.fsync(out.fileno())
                if total and downloaded != total:
                    raise ConnectionError("incomplete response")
            if sha256_file(partial) != expected:
                raise UpdateError("更新包校验失败，文件可能不完整，已保留当前版本。")
            break
        except UpdateError:
            partial.unlink(missing_ok=True)
            metadata.unlink(missing_ok=True)
            raise
        except Exception as exc:
            downloaded = partial.stat().st_size if partial.exists() else 0
            if isinstance(exc, OSError) and exc.errno in {errno.ENOSPC, errno.EACCES, errno.EPERM}:
                raise UpdateError("无法保存更新包，请检查磁盘剩余空间和保存权限；当前版本未改动。") from exc
            if isinstance(exc, urllib.error.HTTPError):
                with exc:
                    if exc.code not in {408, 429, 500, 502, 503, 504}:
                        partial.unlink(missing_ok=True)
                        metadata.unlink(missing_ok=True)
                        raise UpdateError("更新服务器暂时不能提供安装包，请稍后重试。") from exc
                    delay = exc.headers.get("Retry-After", "")
                    if delay.isdigit():
                        retry_delay = min(30, max(retry_delay, int(delay)))
            if cancel.is_set():
                raise UpdateError("已取消更新下载，当前版本未改动；再次更新可继续下载。") from exc
            if attempt + 1 >= max(1, min(int(attempts), 5)) or time.monotonic() > deadline:
                raise UpdateError("更新下载连接中断，当前版本未改动。网络恢复后点“重试更新”可继续。") from exc
            if state:
                state(f"连接中断，{retry_delay} 秒后继续下载（第 {attempt + 1} 次重试）")
            cancel.wait(retry_delay)
    actual = sha256_file(partial)
    if actual != expected:
        partial.unlink(missing_ok=True)
        metadata.unlink(missing_ok=True)
        raise UpdateError("更新包校验失败，已保留当前版本。")
    os.replace(partial, destination)
    metadata.unlink(missing_ok=True)
    os.chmod(destination, 0o600)
    return {"path": str(destination), "bytes": destination.stat().st_size, "sha256": actual}


@contextmanager
def mounted_dmg(package: Path) -> Iterator[Path]:
    proc = subprocess.run(
        ["/usr/bin/hdiutil", "attach", "-plist", "-readonly", "-nobrowse", "-noautoopen", str(package)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=120,
        check=False,
    )
    if proc.returncode != 0:
        raise UpdateError("无法打开更新安装包。")
    try:
        data = plistlib.loads(proc.stdout)
        entities = data.get("system-entities") if isinstance(data, dict) else []
        mount_points = [Path(str(item.get("mount-point"))) for item in (entities or []) if item.get("mount-point")]
        if not mount_points:
            raise UpdateError("更新安装包没有可读取的内容。")
        yield mount_points[-1]
    finally:
        try:
            data = plistlib.loads(proc.stdout)
            entities = data.get("system-entities") if isinstance(data, dict) else []
            detached: set[str] = set()
            for item in reversed(entities or []):
                dev = str(item.get("dev-entry") or "")
                if dev and dev not in detached:
                    subprocess.run(["/usr/bin/hdiutil", "detach", dev], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
                    detached.add(dev)
        except Exception:
            pass


def _find_matching_app(root: Path, expected_bundle_id: str) -> Path:
    candidates = list(root.glob("*.app"))
    if not candidates:
        candidates = [p for p in root.rglob("*.app") if len(p.relative_to(root).parts) <= 3]
    for candidate in candidates:
        try:
            if bundle_identifier(candidate) == expected_bundle_id:
                return candidate
        except Exception:
            continue
    raise UpdateError("更新包里没有找到正确的风聆Studio。")


def stage_update_app(
    package: Path,
    work_dir: Path,
    expected_version: str,
    expected_arch: str,
    expected_bundle_id: str = APP_BUNDLE_ID,
    expected_team_id: str = DEVELOPER_TEAM_ID,
    verify_signature: bool = True,
) -> tuple[Path, dict[str, Any]]:
    stage_root = work_dir / "staged"
    shutil.rmtree(stage_root, ignore_errors=True)
    stage_root.mkdir(parents=True, exist_ok=True)
    suffix = package.suffix.lower()
    if suffix == ".dmg":
        with mounted_dmg(package) as mount_point:
            source_app = _find_matching_app(mount_point, expected_bundle_id)
            staged_app = stage_root / source_app.name
            copy = _run(["/usr/bin/ditto", "--rsrc", "--extattr", str(source_app), str(staged_app)], timeout=300)
            if copy.returncode != 0:
                raise UpdateError("复制更新内容失败，已保留当前版本。")
    elif suffix == ".zip":
        unpacked = stage_root / "unpacked"
        unpacked.mkdir(parents=True, exist_ok=True)
        extract = _run(["/usr/bin/ditto", "-x", "-k", str(package), str(unpacked)], timeout=300)
        if extract.returncode != 0:
            raise UpdateError("解压更新内容失败，已保留当前版本。")
        source_app = _find_matching_app(unpacked, expected_bundle_id)
        staged_app = stage_root / source_app.name
        copy = _run(["/usr/bin/ditto", "--rsrc", "--extattr", str(source_app), str(staged_app)], timeout=300)
        if copy.returncode != 0:
            raise UpdateError("复制更新内容失败，已保留当前版本。")
        shutil.rmtree(unpacked, ignore_errors=True)
    else:
        raise UpdateError("当前更新包格式不支持自动安装。")

    verification = verify_update_app(
        staged_app,
        expected_version=expected_version,
        expected_arch=expected_arch,
        expected_bundle_id=expected_bundle_id,
        expected_team_id=expected_team_id,
        verify_signature=verify_signature,
    )
    return staged_app, verification


INSTALLER_SCRIPT = r'''#!/bin/zsh
set -u

MODE="normal"
if [[ "${1:-}" == "--privileged" ]]; then
  MODE="privileged"
  shift
fi

CURRENT_APP="$1"
NEW_APP="$2"
PID_TO_STOP="$3"
LOG_FILE="$4"
EXPECTED_BUNDLE_ID="$5"
EXPECTED_TEAM_ID="$6"
OWNER_UID="$7"
OWNER_GID="$8"
EXPECTED_VERSION="$9"
EXPECTED_PORT="${10}"
EXPECTED_FAMILY="${11}"
INSTALL_LOCK="${12}"
SELF_PATH="$0"
UPDATER_ROOT="${LOG_FILE:h:h}"
RESTART_MARKER="$UPDATER_ROOT/restart-intent.json"
TRANSACTION_ID=$(/usr/bin/plutil -extract transactionId raw -o - "$RESTART_MARKER" 2>/dev/null || true)

write_restart_marker() {
  local created expires escaped_target temp_marker
  created=$(/bin/date +%s)
  expires=$((created + 120))
  TRANSACTION_ID=$(/usr/bin/uuidgen | /usr/bin/tr -d '-' | /usr/bin/tr '[:upper:]' '[:lower:]')
  escaped_target="${CURRENT_APP//\\/\\\\}"
  escaped_target="${escaped_target//\"/\\\"}"
  temp_marker="$RESTART_MARKER.$$"
  /bin/mkdir -p "$UPDATER_ROOT" 2>/dev/null || true
  /usr/bin/printf '{"transactionId":"%s","expectedVersion":"%s","expectedPort":%s,"expectedFamily":"%s","targetApp":"%s","createdAt":%s,"expiresAt":%s}\n' \
    "$TRANSACTION_ID" "$EXPECTED_VERSION" "$EXPECTED_PORT" "$EXPECTED_FAMILY" "$escaped_target" "$created" "$expires" > "$temp_marker" || return 1
  /bin/chmod 600 "$temp_marker" 2>/dev/null || true
  /usr/sbin/chown "$OWNER_UID:$OWNER_GID" "$temp_marker" 2>/dev/null || true
  /bin/mv -f "$temp_marker" "$RESTART_MARKER"
}

clear_restart_marker() {
  # The parent must not erase a privileged child's unresolved recovery state.
  [[ -e "$RESTART_MARKER.recovery" ]] && return 1
  /bin/rm -f "$RESTART_MARKER" 2>/dev/null || true
}

mark_recovery_pending() {
  /usr/bin/printf '%s\n' "$BACKUP_APP" > "$RESTART_MARKER.recovery" || return 1
  /bin/chmod 600 "$RESTART_MARKER.recovery" 2>/dev/null || true
  /usr/sbin/chown "$OWNER_UID:$OWNER_GID" "$RESTART_MARKER.recovery" 2>/dev/null || true
  log_line "更新恢复尚未完成，已保留应用和原版备份：$BACKUP_APP"
}

log_line() {
  /bin/mkdir -p "${LOG_FILE:h}" 2>/dev/null || true
  /bin/echo "$(/bin/date '+%Y-%m-%d %H:%M:%S') $*" >> "$LOG_FILE" 2>/dev/null || true
}

verify_app() {
  local app="$1"
  [[ -d "$app" ]] || return 10
  local bundle_id
  bundle_id=$(/usr/bin/plutil -extract CFBundleIdentifier raw -o - "$app/Contents/Info.plist" 2>/dev/null) || return 11
  [[ "$bundle_id" == "$EXPECTED_BUNDLE_ID" ]] || return 12
  local family
  family=$(/usr/bin/plutil -extract FenglingInstallFamily raw -o - "$app/Contents/Info.plist" 2>/dev/null) || return 15
  [[ "$family" == "$EXPECTED_FAMILY" ]] || return 16
  /usr/bin/codesign --verify --deep --strict "$app" >/dev/null 2>&1 || return 13
  /usr/bin/codesign -dv --verbose=4 "$app" 2>&1 | /usr/bin/grep -Fq "TeamIdentifier=$EXPECTED_TEAM_ID" || return 14
  return 0
}

pid_is_expected_old_app() {
  /bin/kill -0 "$PID_TO_STOP" 2>/dev/null || return 1
  local uid listener command
  uid=$(/bin/ps -o uid= -p "$PID_TO_STOP" 2>/dev/null | /usr/bin/tr -d ' ')
  [[ "$uid" == "$OWNER_UID" ]] || return 1
  listener=$(/usr/sbin/lsof -nP -iTCP:"$EXPECTED_PORT" -sTCP:LISTEN -t 2>/dev/null | /usr/bin/head -1)
  [[ "$listener" == "$PID_TO_STOP" ]] || return 1
  command=$(/bin/ps -ww -o command= -p "$PID_TO_STOP" 2>/dev/null)
  [[ "$command" == *"$CURRENT_APP/Contents/"* ]] || return 1
  return 0
}

pid_is_running() {
  /bin/kill -0 "$PID_TO_STOP" 2>/dev/null || return 1
  local state
  state=$(/bin/ps -o stat= -p "$PID_TO_STOP" 2>/dev/null | /usr/bin/tr -d ' ')
  # kill -0 对尚未被父进程回收的僵尸进程仍返回成功。僵尸已经不占端口、
  # 也不会继续访问 App 文件，升级事务应把它视为已结束。
  [[ -n "$state" && "$state" != Z* ]]
}

install_direct() {
  local parent="${CURRENT_APP:h}"
  local temp_app="$parent/.风聆Studio.update.$$"
  BACKUP_APP="$parent/.风聆Studio.backup.$$"
  # Never discard a surviving backup (including a previous PID reuse).
  [[ -e "$BACKUP_APP" || -L "$BACKUP_APP" || -L "$temp_app" ]] && return 36
  /bin/rm -rf "$temp_app" 2>/dev/null || true
  /bin/mkdir -p "$parent" || return 20
  /usr/bin/ditto --rsrc --extattr --noqtn "$NEW_APP" "$temp_app" || return 21
  verify_app "$temp_app" || { /bin/rm -rf "$temp_app"; return 22; }
  # Never replace a working app with a copy that can enter install-only mode.
  local copied_attrs
  copied_attrs=$(/usr/bin/xattr "$temp_app") || return 25
  if /bin/echo "$copied_attrs" | /usr/bin/grep -Fxq 'com.apple.quarantine'; then
    /usr/bin/xattr -d com.apple.quarantine "$temp_app" || return 25
    copied_attrs=$(/usr/bin/xattr "$temp_app") || return 25
    /bin/echo "$copied_attrs" | /usr/bin/grep -Fxq 'com.apple.quarantine' && return 25
  fi

  if [[ -e "$CURRENT_APP" ]]; then
    /bin/mv "$CURRENT_APP" "$BACKUP_APP" || { /bin/rm -rf "$temp_app"; return 23; }
  fi
  if /bin/mv "$temp_app" "$CURRENT_APP"; then
    /usr/sbin/chown -R "$OWNER_UID:$OWNER_GID" "$CURRENT_APP" 2>/dev/null || true
    return 0
  fi

  # A failed rename is not permission to delete an unexpected target.
  if [[ -e "$BACKUP_APP" ]]; then
    if [[ -e "$CURRENT_APP" || -L "$CURRENT_APP" ]] || ! /bin/mv "$BACKUP_APP" "$CURRENT_APP"; then
      mark_recovery_pending
      return 36
    fi
  fi
  return 24
}

open_as_owner() {
  # 管理员授权 helper 以 root 运行，但新版窗口、卡密和登录状态
  # 必须回到发起更新的桌面用户会话，不能在 root HOME 下启动。
  if [[ "$(/usr/bin/id -u)" == "$OWNER_UID" ]]; then
    /usr/bin/open -n "$CURRENT_APP" >/dev/null 2>&1
  else
    /bin/launchctl asuser "$OWNER_UID" /usr/bin/sudo -u "#$OWNER_UID" \
      /usr/bin/open -n "$CURRENT_APP" >/dev/null 2>&1
  fi
}

health_check_new_app() {
  /bin/echo "$TRANSACTION_ID" | /usr/bin/grep -Eq '^[0-9a-f]{32}$' || return 32
  open_as_owner || return 30
  for i in {1..80}; do
    for CANDIDATE_PORT in "$EXPECTED_PORT" {23950..24049}; do
      STATUS=$(/usr/bin/curl --noproxy '*' -fsS --connect-timeout 0.2 --max-time 1 "http://127.0.0.1:$CANDIDATE_PORT/api/runtime/identity" 2>/dev/null || true)
      [[ -n "$STATUS" ]] || continue
      STATUS_PID=$(/bin/echo "$STATUS" | /usr/bin/sed -nE 's/.*"instancePid"[[:space:]]*:[[:space:]]*([0-9]+).*/\1/p')
      LISTENER_PID=$(/usr/sbin/lsof -nP -iTCP:"$CANDIDATE_PORT" -sTCP:LISTEN -t 2>/dev/null | /usr/bin/head -1)
      COMMAND=$(/bin/ps -ww -o command= -p "$LISTENER_PID" 2>/dev/null || true)
      if /bin/echo "$STATUS" | /usr/bin/grep -Eq '"appVersion"[[:space:]]*:[[:space:]]*"'"$EXPECTED_VERSION"'"' \
         && /bin/echo "$STATUS" | /usr/bin/grep -Eq '"engineProtocol"[[:space:]]*:[[:space:]]*2' \
         && /bin/echo "$STATUS" | /usr/bin/grep -Eq '"nativeUiReady"[[:space:]]*:[[:space:]]*true' \
         && /bin/echo "$STATUS" | /usr/bin/grep -Fq '"updaterTransactionId": "'"$TRANSACTION_ID"'"' \
         && [[ -n "$STATUS_PID" && "$STATUS_PID" == "$LISTENER_PID" ]] \
         && [[ "$COMMAND" == *"$CURRENT_APP/Contents/"* ]]; then
        /bin/rm -rf "$BACKUP_APP" 2>/dev/null || true
        clear_restart_marker
        return 0
      fi
    done
    /bin/sleep 0.5
  done
  return 31
}

new_pid_is_expected() {
  local pid="$1" uid executable
  /bin/kill -0 "$pid" 2>/dev/null || return 1
  uid=$(/bin/ps -o uid= -p "$pid" 2>/dev/null | /usr/bin/tr -d ' ')
  [[ "$uid" == "$OWNER_UID" ]] || return 1
  executable=$(/usr/sbin/lsof -a -p "$pid" -d txt -Fn 2>/dev/null | /usr/bin/sed -n 's/^n//p' | /usr/bin/head -1)
  [[ -n "$executable" && "$executable" == "$CURRENT_APP/Contents/"* ]]
}

stop_new_app() {
  local pids pid remaining
  pids=$(/bin/ps -axo pid=,command= | /usr/bin/awk -v needle="$CURRENT_APP/Contents/" 'index($0, needle) {print $1}')
  for pid in ${(f)pids}; do
    [[ -n "$pid" ]] || continue
    new_pid_is_expected "$pid" || continue
    /bin/kill -TERM "$pid" 2>/dev/null || true
  done
  for i in {1..40}; do
    /bin/sleep 0.2
    pids=$(/bin/ps -axo pid=,command= | /usr/bin/awk -v needle="$CURRENT_APP/Contents/" 'index($0, needle) {print $1}')
    remaining=""
    for pid in ${(f)pids}; do
      [[ -n "$pid" ]] && new_pid_is_expected "$pid" && remaining="$remaining $pid"
    done
    [[ -z "$remaining" ]] && return 0
  done
  return 1
}

rollback_and_reopen() {
  log_line "新版启动自检失败，正在自动恢复原版本"
  if ! stop_new_app; then
    log_line "新版进程仍在运行，为保护文件已停止回滚"
    mark_recovery_pending
    return 1
  fi
  local failed_app="$BACKUP_APP.failed-new"
  if [[ ! -d "$BACKUP_APP" || -L "$BACKUP_APP" || -L "$CURRENT_APP" || -e "$failed_app" || -L "$failed_app" ]]; then
    mark_recovery_pending
    return 1
  fi
  verify_app "$BACKUP_APP" || { mark_recovery_pending; return 1; }
  mark_recovery_pending || return 1
  if [[ -e "$CURRENT_APP" ]] && ! /bin/mv "$CURRENT_APP" "$failed_app"; then
    mark_recovery_pending
    return 1
  fi
  if [[ -e "$CURRENT_APP" || -L "$CURRENT_APP" ]] || ! /bin/mv "$BACKUP_APP" "$CURRENT_APP"; then
    # Put the candidate back if restoring the old app failed. Even if this
    # second rename also fails, both copies survive and the marker is kept.
    if [[ ! -e "$CURRENT_APP" && ! -L "$CURRENT_APP" && -d "$failed_app" ]]; then
      /bin/mv "$failed_app" "$CURRENT_APP" || true
    fi
    mark_recovery_pending
    return 1
  fi
  /usr/sbin/chown -R "$OWNER_UID:$OWNER_GID" "$CURRENT_APP" 2>/dev/null || true
  /bin/rm -f "$RESTART_MARKER.recovery" 2>/dev/null || true
  clear_restart_marker
  open_as_owner || { log_line "原版本已恢复，但未能自动打开，请从应用程序打开"; return 1; }
  # Only the candidate from this completed rollback is disposable. Unresolved
  # recovery paths above keep both copies; never touch an unrelated backup.
  if [[ ! -e "$RESTART_MARKER.recovery" && ! -L "$RESTART_MARKER.recovery" && -d "$failed_app" && ! -L "$failed_app" ]]; then
    /bin/rm -rf -- "$failed_app" || log_line "原版本已恢复，但本次失败新包未能清理"
  fi
  return 0
}

if [[ "$MODE" == "privileged" ]]; then
  install_direct
  RESULT=$?
  if [[ "$RESULT" -eq 0 ]]; then
    health_check_new_app && exit 0
    rollback_and_reopen
    exit 31
  fi
  exit "$RESULT"
fi

zmodload zsh/system || exit 35
zsystem flock -t 1 -f INSTALL_LOCK_FD "$INSTALL_LOCK" || { log_line "另一个安装正在进行，保留当前版本"; exit 35; }
[[ -e "$RESTART_MARKER.recovery" ]] && { log_line "存在未完成的更新恢复，保留全部副本并停止覆盖"; exit 36; }
log_line "自动更新开始：$CURRENT_APP"
write_restart_marker || { log_line "无法写入更新重启标记，已停止更新"; exit 32; }
/bin/sleep 1
if pid_is_running; then
  if ! pid_is_expected_old_app; then
    log_line "原进程身份已变化，为防止误结束已停止更新"
    clear_restart_marker
    exit 33
  fi
  /bin/kill -TERM "$PID_TO_STOP" 2>/dev/null || true
  for i in {1..80}; do
    pid_is_running || break
    /bin/sleep 0.25
  done
  if pid_is_running; then
    pid_is_expected_old_app && /bin/kill -KILL "$PID_TO_STOP" 2>/dev/null || true
    /bin/sleep 0.5
    if pid_is_running; then
      log_line "原进程未能安全结束，已停止更新"
      clear_restart_marker
      exit 34
    fi
  fi
fi

install_direct
DIRECT_RESULT=$?
[[ "$DIRECT_RESULT" -eq 36 ]] && exit 36
if [[ "$DIRECT_RESULT" -eq 0 ]]; then
  if health_check_new_app; then
    log_line "自动更新成功并通过启动自检"
    exit 0
  fi
  rollback_and_reopen
  exit 31
fi

if [[ "$DIRECT_RESULT" -eq 22 ]]; then
  log_line "更新内容二次签名校验失败，保留并重新打开当前版本"
  clear_restart_marker
  [[ -d "$CURRENT_APP" ]] && open_as_owner || true
  exit "$DIRECT_RESULT"
fi

log_line "普通权限替换失败，申请 macOS 管理员授权"
/usr/bin/osascript - "$SELF_PATH" "$CURRENT_APP" "$NEW_APP" "$PID_TO_STOP" "$LOG_FILE" "$EXPECTED_BUNDLE_ID" "$EXPECTED_TEAM_ID" "$OWNER_UID" "$OWNER_GID" "$EXPECTED_VERSION" "$EXPECTED_PORT" "$EXPECTED_FAMILY" "$INSTALL_LOCK" <<'APPLESCRIPT'
on run argv
  set commandText to quoted form of (item 1 of argv) & " --privileged " & quoted form of (item 2 of argv) & " " & quoted form of (item 3 of argv) & " " & quoted form of (item 4 of argv) & " " & quoted form of (item 5 of argv) & " " & quoted form of (item 6 of argv) & " " & quoted form of (item 7 of argv) & " " & quoted form of (item 8 of argv) & " " & quoted form of (item 9 of argv) & " " & quoted form of (item 10 of argv) & " " & quoted form of (item 11 of argv) & " " & quoted form of (item 12 of argv)
  set commandText to commandText & " " & quoted form of (item 13 of argv)
  do shell script commandText with administrator privileges
end run
APPLESCRIPT
RESULT=$?
if [[ "$RESULT" -eq 0 ]]; then
  log_line "自动更新成功（管理员授权）"
  clear_restart_marker
  exit 0
fi

log_line "自动更新失败或用户取消授权，重新打开当前版本"
clear_restart_marker
if [[ -d "$CURRENT_APP" ]]; then
  open_as_owner || true
fi
exit "$RESULT"
'''


def write_installer_script(work_dir: Path) -> Path:
    script = work_dir / "install_update.zsh"
    script.write_text(INSTALLER_SCRIPT, encoding="utf-8")
    os.chmod(script, 0o700)
    return script


def launch_installer(
    current_app: Path,
    staged_app: Path,
    work_dir: Path,
    pid_to_stop: int,
    expected_bundle_id: str = APP_BUNDLE_ID,
    expected_team_id: str = DEVELOPER_TEAM_ID,
    expected_version: str = "",
    expected_port: int = 23940,
    expected_family: str = "",
) -> dict[str, Any]:
    target = install_target_for(current_app)
    import manual_upgrade
    install_lock = manual_upgrade.installation_record_path(target).with_suffix(".lock")
    fd = os.open(install_lock, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    os.close(fd)
    script = write_installer_script(work_dir)
    log_file = work_dir / "install.log"
    uid = os.getuid()
    gid = os.getgid()
    proc = subprocess.Popen(
        [
            "/bin/zsh", str(script), str(target), str(staged_app), str(int(pid_to_stop)),
            str(log_file), expected_bundle_id, expected_team_id, str(uid), str(gid), str(expected_version),
            str(int(expected_port)), str(expected_family), str(install_lock),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )
    return {"helperPid": proc.pid, "targetApp": str(target), "logFile": str(log_file)}


def make_work_dir(data_root: Path, version: str) -> Path:
    root = data_root / "updater"
    root.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    cleanup_stale_update_workdirs(root)
    return Path(tempfile.mkdtemp(prefix=f"v{version}-", dir=str(root)))


def cleanup_stale_update_workdirs(
    root: Path, *, now: Optional[float] = None, max_age_seconds: float = 7 * 86400,
) -> int:
    """Remove only old updater-owned direct children; customer data is elsewhere."""
    root = Path(root)
    try:
        if root.is_symlink() or root.stat().st_uid != os.getuid():
            return 0
        children = list(root.iterdir())
    except OSError:
        return 0
    cutoff = float(time.time() if now is None else now) - max(3600.0, float(max_age_seconds))
    removed = 0
    for child in children:
        try:
            info = child.lstat()
            if (child.is_symlink() or not child.is_dir() or info.st_uid != os.getuid()
                    or info.st_mtime >= cutoff
                    or not re.fullmatch(r"v[^/]{1,64}-[A-Za-z0-9_]{6,}", child.name)):
                continue
            shutil.rmtree(child)
            removed += 1
        except OSError:
            continue
    return removed
