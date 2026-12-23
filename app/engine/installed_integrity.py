"""Installation-only recovery of unsealed CPython caches.

Never relax signature validation. A disposable copy must pass the *complete*
official verifier after removing only unsealed bytecode before the installed
copy is touched. Quarantined files are retained outside the App, never loaded.
"""
from __future__ import annotations

import hashlib
import os
import platform_compat as compat
from pathlib import Path
import plistlib
import re
import stat
import tempfile
import uuid


class CacheRecoveryError(RuntimeError):
    pass


def _regular_stamp(path: Path):
    fd = compat.os_open(path, os.O_RDONLY | compat.O_NOFOLLOW | compat.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_size > 64 * 1024 * 1024):
            raise CacheRecoveryError("缓存文件类型或大小异常")
        digest = hashlib.sha256()
        read_size = 0
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            read_size += len(chunk)
            if read_size > info.st_size:
                raise CacheRecoveryError("检查期间缓存发生变化")
            digest.update(chunk)
        after = os.fstat(stream.fileno())
        if read_size != info.st_size or after.st_mtime_ns != info.st_mtime_ns:
            raise CacheRecoveryError("检查期间缓存发生变化")
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, digest.digest())


def _plain_parents(path: Path, root: Path):
    current = path.parent
    while current != root:
        if current.is_symlink() or not current.is_dir():
            raise CacheRecoveryError("缓存目录类型异常")
        if current == current.parent:
            raise CacheRecoveryError("缓存目录越界")
        current = current.parent
    if root.is_symlink():
        raise CacheRecoveryError("应用目录类型异常")


def _candidates(app: Path):
    manifest = app / "Contents/_CodeSignature/CodeResources"
    _plain_parents(manifest, app)
    info = manifest.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > 16 * 1024 * 1024:
        raise CacheRecoveryError("签名清单异常")
    sealed = plistlib.loads(manifest.read_bytes())
    names = set(sealed.get("files", {})) | set(sealed.get("files2", {}))
    resources = app / "Contents/Resources"
    candidates = {}
    total = 0
    for directory, dirs, files in os.walk(resources, followlinks=False):
        dirs[:] = [name for name in dirs if not (Path(directory) / name).is_symlink()]
        parent = Path(directory)
        if parent.name != "__pycache__":
            continue
        for name in files:
            if not re.fullmatch(r"[A-Za-z0-9_.]+\.cpython-[0-9]+(?:\.opt-[0-9]+)?\.pyc", name):
                continue
            path = parent / name
            rel = path.relative_to(app)
            if str(path.relative_to(app / "Contents")) in names:
                continue  # Signed bytecode is product content, never cleanup.
            _plain_parents(path, app)
            stamp = _regular_stamp(path)
            total += stamp[2]
            if len(candidates) >= 2000 or total > 64 * 1024 * 1024:
                raise CacheRecoveryError("缓存恢复超过安全范围")
            candidates[rel] = stamp
    return candidates


def verify_or_recover_installed_cache(app: Path, version: str, *, verify, copy):
    """Called only after an explicit installation request for a known target."""
    app = Path(app).absolute()
    try:
        verify(app, version)
        return {"recoveredCaches": 0}
    except Exception as original:
        if app.is_symlink() or not app.is_dir():
            raise CacheRecoveryError("现有安装未通过完整性检查") from original
        try:
            candidates = _candidates(app)
            if not candidates:
                raise CacheRecoveryError("现有安装未通过完整性检查")
            with tempfile.TemporaryDirectory(prefix="fengling-integrity-") as temporary:
                snapshot = Path(temporary) / "Verified.app"
                copy(app, snapshot)
                for rel in candidates:
                    target = snapshot / rel
                    _plain_parents(target, snapshot)
                    _regular_stamp(target)
                    target.unlink()
                # CodeResources is authenticated by this full signature check,
                # not trusted merely because its plist could be parsed.
                verify(snapshot, version)
                for rel, expected in candidates.items():
                    _plain_parents(app / rel, app)
                    if _regular_stamp(app / rel) != expected:
                        raise CacheRecoveryError("检查期间现有安装发生变化")
                root = Path.home() / "Library/Application Support/FenglingInstaller"
                root.mkdir(mode=0o700, parents=True, exist_ok=True)
                if root.is_symlink() or not compat.owned_by_current_user(root.stat()):
                    raise CacheRecoveryError("恢复备份位置异常")
                backup = root / ("bytecode-backup-" + uuid.uuid4().hex)
                backup.mkdir(mode=0o700)
                moved = []
                try:
                    for rel, expected in candidates.items():
                        source = app / rel
                        _plain_parents(source, app)
                        if _regular_stamp(source) != expected:
                            raise CacheRecoveryError("检查期间现有安装发生变化")
                        destination = backup / rel
                        destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                        os.replace(source, destination)
                        moved.append((rel, destination))
                    # Do not execute or stop anything until the real installation
                    # (not just its snapshot) passes the original full verifier.
                    verify(app, version)
                except Exception:
                    restore_failed = False
                    for rel, saved in reversed(moved):
                        try:
                            destination = app / rel
                            _plain_parents(destination, app)
                            destination.parent.mkdir(parents=True, exist_ok=True)
                            if destination.exists() or destination.is_symlink():
                                restore_failed = True
                                continue
                            os.replace(saved, destination)
                        except Exception:
                            restore_failed = True
                    if restore_failed:
                        raise CacheRecoveryError("现有安装校验失败，缓存备份已保留待恢复")
                    raise
                return {"recoveredCaches": len(candidates)}
        except Exception as error:
            raise CacheRecoveryError("现有安装未通过完整性检查，已保留文件") from error
