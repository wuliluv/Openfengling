"""风聆Studio 跨平台适配层（Mac / Windows）。

规矩：
- Mac 上一律直接交出标准库原物（``fcntl`` 模块、``os.open``、``os.O_*`` 常量），
  调用方的行为与引入本模块前逐字节一致。
- Windows 上给出等价实现；绝不修改全局 ``os`` / ``fcntl`` 等模块。
- 本模块只做操作系统差异，不含任何业务逻辑。
"""
from __future__ import annotations

import errno
import os
import platform
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional

IS_WINDOWS = os.name == "nt"
IS_MAC = sys.platform == "darwin"


# ── 子进程 ──────────────────────────────────────────────────────────────────
if IS_WINDOWS:
    CREATE_NO_WINDOW = 0x08000000
    CREATE_NEW_PROCESS_GROUP = 0x00000200
else:
    CREATE_NO_WINDOW = 0
    CREATE_NEW_PROCESS_GROUP = 0


# Windows 源码导入、离线处理与安装包验证通过后启用（PR #72）。
# 真实账户上传仍由用户在 Windows 真机验收；不由 CI 替代。
UPLOAD_CORE_READY = True
UPLOAD_CORE_PENDING_MESSAGE = "Windows 版的上传功能还在移植，这个测试版暂时不能上传。分轨、下载、歌曲库等其他功能可以正常使用。"


def windows_work_area_rect() -> Optional[tuple[int, int, int, int]]:
    """Windows 桌面可用区域 (左, 上, 宽, 高)，去掉任务栏，按系统缩放换算成逻辑像素。"""
    if not IS_WINDOWS:
        return None
    try:
        import ctypes
        from ctypes import wintypes
        rect = wintypes.RECT()
        if not ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):  # SPI_GETWORKAREA
            return None
        try:
            dpi = int(ctypes.windll.user32.GetDpiForSystem()) or 96
        except Exception:
            dpi = 96
        scale = dpi / 96.0
        left, top = int(rect.left / scale), int(rect.top / scale)
        width, height = int((rect.right - rect.left) / scale), int((rect.bottom - rect.top) / scale)
        return (left, top, width, height) if width > 0 and height > 0 else None
    except Exception:
        return None


def windows_work_area_logical() -> Optional[tuple[int, int]]:
    rect = windows_work_area_rect()
    return (rect[2], rect[3]) if rect else None


def center_in_work_area(width: int, height: int,
                        work_area_rect: Optional[tuple[int, int, int, int]] = None
                        ) -> tuple[Optional[int], Optional[int]]:
    """Windows：把窗口放在可用区域正中（系统默认会层叠到右下、超出小屏）。Mac 返回 (None, None) 用默认位置。"""
    if not IS_WINDOWS:
        return None, None
    rect = work_area_rect or windows_work_area_rect()
    if not rect:
        return None, None
    left, top, area_w, area_h = rect
    return left + max(0, (area_w - width) // 2), top + max(0, (area_h - height) // 2)


def fit_window_size(width: int, height: int, min_size: Optional[tuple[int, int]] = None,
                    work_area: Optional[tuple[int, int]] = None) -> tuple[int, int, Optional[tuple[int, int]]]:
    """窗口不超出屏幕可用区域（小屏笔记本 1366×768 常见）。Mac 原样返回。"""
    if not IS_WINDOWS:
        return width, height, min_size
    area = work_area or windows_work_area_logical()
    if not area:
        return width, height, min_size
    margin = 24
    fitted_w = max(640, min(width, area[0] - margin))
    fitted_h = max(480, min(height, area[1] - margin))
    fitted_min = (min(min_size[0], fitted_w), min(min_size[1], fitted_h)) if min_size else None
    return fitted_w, fitted_h, fitted_min


def exe_name(name: str) -> str:
    """Executable file name on this platform (Windows needs ``.exe``)."""
    return f"{name}.exe" if IS_WINDOWS and not name.lower().endswith(".exe") else name


def windows_install_root(engine_dir: "os.PathLike[str] | str") -> Optional[Path]:
    """Return the install root when running from the packaged Windows layout.

    Layout: ``<root>\\engine``, ``<root>\\python\\pythonw.exe``,
    ``<root>\\bin\\ffmpeg.exe``, and the marker ``<root>\\fengling-install.json``.
    Source checkouts and Mac never match, so they keep their PATH fallbacks.
    """
    if not IS_WINDOWS:
        return None
    root = Path(engine_dir).resolve().parent
    if (root / "fengling-install.json").is_file() and (root / "python" / "pythonw.exe").is_file():
        return root
    return None


def no_window_kwargs() -> dict[str, Any]:
    """Windows 上不让命令行子进程闪出黑色控制台窗口；Mac 上为空。"""
    return {"creationflags": CREATE_NO_WINDOW} if IS_WINDOWS else {}


def temp_dir_kwargs() -> dict[str, Any]:
    """Windows：临时目录清理放在原子发布之后，杀毒或索引短暂占用刚关闭的文件时，
    清理失败不能把已完成的导出判成失败；Mac 为空，行为不变。"""
    return {"ignore_cleanup_errors": True} if IS_WINDOWS else {}


# ERROR_ACCESS_DENIED / ERROR_SHARING_VIOLATION / ERROR_LOCK_VIOLATION
_SHARING_WINERRORS = frozenset({5, 32, 33})


def retry_sharing(operation: Any, seconds: float = 3.0) -> Any:
    """Windows：改名、替换或删除碰上杀毒、索引、同步盘短暂占用时退避重试。

    Mac 只调用一次 ``operation()``，行为不变。只重试 WinError 5/32/33；
    FileExistsError 绝不重试，不覆盖已有文件的语义由调用方保持。超时后原样抛出。
    """
    if not IS_WINDOWS:
        return operation()
    deadline = time.monotonic() + seconds
    delay = 0.05
    while True:
        try:
            return operation()
        except FileExistsError:
            raise
        except OSError as error:
            if getattr(error, "winerror", None) not in _SHARING_WINERRORS or time.monotonic() + delay > deadline:
                raise
        time.sleep(delay)
        delay = min(delay * 2, 0.5)


# 分轨账本和分轨节流文件是在付费提交前、持锁写的两份小文件：登录助手只等 1.8 秒回执，
# 所以只给很短的预算，两份合计不超过约 0.25 秒；仍被占用就照旧报错并回滚。
SHORT_SHARING_RETRY_SECONDS = 0.12


def replace_retrying_sharing(source: Any, destination: Any,
                             seconds: float = SHORT_SHARING_RETRY_SECONDS) -> None:
    """Windows：``os.replace`` 碰上短暂占用时按 ``retry_sharing`` 退避；Mac 只替换一次。"""
    retry_sharing(lambda: os.replace(source, destination), seconds=seconds)


def windows_io_path(path: Path, *, reserve: int = 0) -> Path:
    """Use extended DOS/UNC syntax when a descendant may reach MAX_PATH."""
    if not IS_WINDOWS:
        return path
    absolute = os.path.abspath(path)
    if absolute.startswith(("\\\\?\\", "\\\\.\\")):
        return Path(absolute)
    if len(absolute.encode("utf-16-le", "surrogatepass")) // 2 + reserve < 260:
        return path
    if absolute.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + absolute[2:])
    return Path("\\\\?\\" + absolute)


def display_path(path: Path) -> str:
    """Keep Windows' internal I/O prefix out of display text and cache keys."""
    value = str(path)
    if IS_WINDOWS and value.startswith("\\\\?\\UNC\\"):
        return "\\\\" + value[8:]
    if IS_WINDOWS and value.startswith("\\\\?\\"):
        return value[4:]
    return value


def new_session_kwargs() -> dict[str, Any]:
    """子进程自成一组，方便整组停止。Mac 原样用 ``start_new_session=True``。"""
    if IS_WINDOWS:
        return {"creationflags": CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW}
    return {"start_new_session": True}


def terminate_process_tree(proc: Any, sig: Optional[int] = None) -> None:
    """停止子进程及其派生的进程。Mac 上等价于 ``os.killpg(pid, sig)``。"""
    if not IS_WINDOWS:
        import signal
        os.killpg(proc.pid, signal.SIGTERM if sig is None else sig)
        return
    completed = subprocess.run(
        ["taskkill", "/PID", str(int(proc.pid)), "/T", "/F"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        timeout=15, check=False, creationflags=CREATE_NO_WINDOW,
    )
    if completed.returncode != 0 and proc.poll() is None:
        proc.terminate()


# ── 文件打开 ────────────────────────────────────────────────────────────────
if not IS_WINDOWS:
    import fcntl  # noqa: F401  原物导出，Mac 行为不变

    O_NOFOLLOW = os.O_NOFOLLOW
    O_NONBLOCK = os.O_NONBLOCK
    O_DIRECTORY = os.O_DIRECTORY
    supports_dir_fd = True

    def os_open(path: Any, flags: int, mode: int = 0o777, *, dir_fd: Any = None) -> int:
        # 每次现查 os.open，测试里对 os.open 的替换照常生效。
        return os.open(path, flags, mode, dir_fd=dir_fd)
else:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    # 这两个是本模块自用的标记位，CRT 的 _wopen 不认识，交给 os.open 前会去掉。
    O_NOFOLLOW = 0x40000000
    O_DIRECTORY = 0x20000000
    O_NONBLOCK = 0
    supports_dir_fd = False
    _FILE_ATTRIBUTE_REPARSE_POINT = 0x400

    def _is_link_like(info: os.stat_result) -> bool:
        attributes = int(getattr(info, "st_file_attributes", 0) or 0)
        return stat.S_ISLNK(info.st_mode) or bool(attributes & _FILE_ATTRIBUTE_REPARSE_POINT)

    def _loop_error(path: Any) -> OSError:
        return OSError(errno.ELOOP, "拒绝跟随链接或重解析点", str(path))

    def os_open(path: Any, flags: int, mode: int = 0o777, *, dir_fd: Any = None) -> int:
        """Windows 版 ``os.open``：二进制、不继承；带 O_NOFOLLOW 时拒绝链接和重解析点。

        Windows 没有 dir_fd，调用方需要自己把父目录和名字拼成完整路径。
        """
        if dir_fd is not None:
            raise NotImplementedError("Windows 不支持 dir_fd，请传完整路径")
        nofollow = bool(flags & O_NOFOLLOW)
        if flags & O_DIRECTORY:
            raise NotADirectoryError(errno.ENOTDIR, "Windows 不能用 os.open 打开目录", str(path))
        before: Optional[os.stat_result] = None
        if nofollow:
            try:
                before = os.lstat(path)
            except FileNotFoundError:
                before = None
            if before is not None and _is_link_like(before):
                raise _loop_error(path)
        real_flags = (flags & ~(O_NOFOLLOW | O_DIRECTORY)) | os.O_BINARY | os.O_NOINHERIT
        fd = os.open(path, real_flags, mode)
        if nofollow:
            try:
                after = os.lstat(path)
                opened = os.fstat(fd)
                if _is_link_like(after) or (after.st_ino, after.st_dev) != (opened.st_ino, opened.st_dev):
                    raise _loop_error(path)
            except BaseException:
                os.close(fd)
                raise
        return fd

    # ── Windows 文件锁：用 LockFileEx 模拟 flock ─────────────────────────────
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class _OVERLAPPED(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_size_t),
            ("InternalHigh", ctypes.c_size_t),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    _kernel32.LockFileEx.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
        wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_OVERLAPPED),
    ]
    _kernel32.LockFileEx.restype = wintypes.BOOL
    _kernel32.UnlockFileEx.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
        wintypes.DWORD, ctypes.POINTER(_OVERLAPPED),
    ]
    _kernel32.UnlockFileEx.restype = wintypes.BOOL

    _LOCKFILE_FAIL_IMMEDIATELY = 0x1
    _LOCKFILE_EXCLUSIVE_LOCK = 0x2
    _ERROR_LOCK_VIOLATION = 33
    _ERROR_NOT_LOCKED = 158
    # 锁文件末尾以外极远处的 1 个字节。Windows 的区间锁是强制锁，锁住真实内容
    # 会让其它句柄读写失败；锁在远处只起「互斥标记」作用，和 flock 的建议锁一致。
    _LOCK_OFFSET_HIGH = 0x7FFFFFFF

    def _overlapped() -> _OVERLAPPED:
        value = _OVERLAPPED()
        value.Offset = 0
        value.OffsetHigh = _LOCK_OFFSET_HIGH
        return value

    class _WindowsFcntl:
        """只实现本项目用到的 ``flock`` 与四个常量。"""

        LOCK_SH = 1
        LOCK_EX = 2
        LOCK_NB = 4
        LOCK_UN = 8

        def flock(self, fd: int, operation: int) -> None:
            handle = msvcrt.get_osfhandle(fd)
            if operation & self.LOCK_UN:
                overlapped = _overlapped()
                if not _kernel32.UnlockFileEx(handle, 0, 1, 0, ctypes.byref(overlapped)):
                    error = ctypes.get_last_error()
                    if error != _ERROR_NOT_LOCKED:
                        raise ctypes.WinError(error)
                return
            flags = 0
            if operation & self.LOCK_EX:
                flags |= _LOCKFILE_EXCLUSIVE_LOCK
            if operation & self.LOCK_NB:
                flags |= _LOCKFILE_FAIL_IMMEDIATELY
            overlapped = _overlapped()
            if not _kernel32.LockFileEx(handle, flags, 0, 1, 0, ctypes.byref(overlapped)):
                error = ctypes.get_last_error()
                if error == _ERROR_LOCK_VIOLATION:
                    raise BlockingIOError(errno.EAGAIN, "文件正被另一个进程占用")
                raise ctypes.WinError(error)

    fcntl = _WindowsFcntl()


def file_change_time(info: os.stat_result, *, fd: Optional[int] = None, path: Any = None) -> int:
    """Same semantic metadata-change clock for path and descriptor identities.

    Python 3.12 Windows stat/fstat st_ctime disagree (creation vs change time).
    FILE_BASIC_INFO.ChangeTime retains same-size/restored-mtime tamper detection.
    Mac keeps its original nanosecond ctime, with no extra opens.
    """
    if not IS_WINDOWS:
        return info.st_ctime_ns
    if fd is None:
        if path is None:
            raise ValueError("Windows change-time lookup needs a descriptor or path")
        descriptor = os_open(path, os.O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
        try:
            opened = os.fstat(descriptor)
            if (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns) != (
                    info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns):
                raise OSError(errno.EAGAIN, "文件在校验期间发生变化")
            return file_change_time(opened, fd=descriptor)
        finally:
            os.close(descriptor)
    class FileBasicInfo(ctypes.Structure):
        _fields_ = [("CreationTime", ctypes.c_int64), ("LastAccessTime", ctypes.c_int64),
                    ("LastWriteTime", ctypes.c_int64), ("ChangeTime", ctypes.c_int64),
                    ("FileAttributes", wintypes.DWORD)]
    get_info = _kernel32.GetFileInformationByHandleEx
    get_info.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    get_info.restype = wintypes.BOOL
    value = FileBasicInfo()
    if not get_info(msvcrt.get_osfhandle(fd), 0, ctypes.byref(value), ctypes.sizeof(value)):
        raise ctypes.WinError(ctypes.get_last_error())
    return int(value.ChangeTime)


def os_open_for_cleanup(path: Any) -> int:
    """Keep the file lease while unlinking: Windows handle must share DELETE.

    This is restricted to existing, no-follow regular-file cleanup callers.
    Other readers still retain their locks and normal sharing restrictions.
    """
    if not IS_WINDOWS:
        return os_open(path, os.O_RDONLY | O_NOFOLLOW)
    before = os.lstat(path)
    if _is_link_like(before):
        raise _loop_error(path)
    create = _kernel32.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    close = _kernel32.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL
    # GENERIC_READ; SHARE_READ|WRITE|DELETE; OPEN_EXISTING; OPEN_REPARSE_POINT.
    handle = create(os.fspath(path), 0x80000000, 7, None, 3, 0x00200000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        close(handle)
        raise
    try:
        os.set_inheritable(fd, False)
        after, opened = os.lstat(path), os.fstat(fd)
        if (_is_link_like(after) or (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino)
                or (after.st_dev, after.st_ino) != (opened.st_dev, opened.st_ino)):
            raise _loop_error(path)
        return fd
    except BaseException:
        os.close(fd)
        raise


def fsync_directory(path: Any) -> None:
    """把目录项（rename 结果）刷到磁盘。

    Mac 原样「打开目录 → fsync → 关闭」，出错照常抛出。Windows 的 CRT 打不开目录，
    os.replace 本身由 NTFS 日志保证原子；这里不假装做到了目录级掉电持久。
    """
    if IS_WINDOWS:
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def fchmod(fd: int, mode: int) -> None:
    """Mac 原样 ``os.fchmod``；Windows 没有 POSIX 权限位，数据目录本身就是当前用户私有的。"""
    if IS_WINDOWS:
        return
    os.fchmod(fd, mode)


def owned_by_current_user(info: os.stat_result) -> bool:
    """Mac 比对 st_uid；Windows 的 st_uid 恒为 0，改由数据目录位于用户私有目录来保证。"""
    if IS_WINDOWS:
        return True
    return info.st_uid == os.getuid()


# ── 数据目录 ────────────────────────────────────────────────────────────────
def app_data_base(app_name: str) -> Path:
    """Mac：~/Library/Application Support/<app>；Windows：%LOCALAPPDATA%\\<app>。"""
    if IS_WINDOWS:
        local = os.environ.get("LOCALAPPDATA", "").strip()
        root = Path(local) if local else Path.home() / "AppData" / "Local"
        return root / app_name
    return Path.home() / "Library" / "Application Support" / app_name


def os_version_text() -> str:
    if IS_MAC:
        return platform.mac_ver()[0] or platform.release()
    if IS_WINDOWS:
        release, version, _csd, _ptype = platform.win32_ver()
        return f"Windows {release} {version}".strip()
    return platform.release()


# ── 打开文件夹、网址、浏览器（只给 Windows 用；Mac 调用方保留原来的 open 命令）──
def open_folder(path: Path) -> None:
    os.startfile(str(path))  # type: ignore[attr-defined]


def reveal_in_folder(path: Path) -> None:
    subprocess.Popen(f'explorer.exe /select,"{display_path(path)}"', creationflags=CREATE_NO_WINDOW)


def open_url_default(url: str) -> bool:
    try:
        os.startfile(url)  # type: ignore[attr-defined]
        return True
    except OSError:
        return False


_WINDOWS_BROWSERS = {
    "chrome": {
        "exe": "chrome.exe",
        "names": ("Google Chrome",),
        "candidates": (
            ("ProgramFiles", r"Google\Chrome\Application\chrome.exe"),
            ("ProgramFiles(x86)", r"Google\Chrome\Application\chrome.exe"),
            ("LOCALAPPDATA", r"Google\Chrome\Application\chrome.exe"),
        ),
        "profiles": ("LOCALAPPDATA", r"Google\Chrome\User Data"),
    },
    "edge": {
        "exe": "msedge.exe",
        "names": ("Microsoft Edge",),
        "candidates": (
            ("ProgramFiles(x86)", r"Microsoft\Edge\Application\msedge.exe"),
            ("ProgramFiles", r"Microsoft\Edge\Application\msedge.exe"),
            ("LOCALAPPDATA", r"Microsoft\Edge\Application\msedge.exe"),
        ),
        "profiles": ("LOCALAPPDATA", r"Microsoft\Edge\User Data"),
    },
}

_PROGID_BROWSER_NAMES = {
    "chromehtml": "Google Chrome",
    "msedgehtm": "Microsoft Edge",
    "firefoxurl": "Firefox",
    "bravehtml": "Brave",
    "operastable": "Opera",
    "ie.http": "Internet Explorer",
}


def _browser_family(name_or_family: str) -> str:
    text = str(name_or_family or "").strip().lower()
    if text in {"chrome", "google chrome"}:
        return "chrome"
    if text in {"edge", "microsoft edge", "msedge"}:
        return "edge"
    return ""


def _registry_app_path(exe: str) -> str:
    if not IS_WINDOWS:
        return ""
    import winreg
    key_path = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe}"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, key_path) as key:
                value, _kind = winreg.QueryValueEx(key, None)
                if value:
                    return str(value).strip().strip('"')
        except OSError:
            continue
    return ""


def browser_executable(name_or_family: str) -> str:
    """返回 Windows 上 Chrome / Edge 的程序路径；没装返回空串。"""
    family = _browser_family(name_or_family)
    spec = _WINDOWS_BROWSERS.get(family)
    if not spec or not IS_WINDOWS:
        return ""
    found = _registry_app_path(str(spec["exe"]))
    if found and Path(found).is_file():
        return found
    for env_name, relative in spec["candidates"]:  # type: ignore[union-attr]
        base = os.environ.get(env_name, "").strip()
        if base and (Path(base) / relative).is_file():
            return str(Path(base) / relative)
    return ""


def browser_profile_root(name_or_family: str) -> Optional[Path]:
    spec = _WINDOWS_BROWSERS.get(_browser_family(name_or_family))
    if not spec:
        return None
    env_name, relative = spec["profiles"]  # type: ignore[misc]
    base = os.environ.get(env_name, "").strip()
    return Path(base) / relative if base else None


def open_url_in_browser(name_or_family: str, url: str, profile_directory: str = "") -> bool:
    exe = browser_executable(name_or_family)
    if not exe:
        return False
    args = [exe]
    if profile_directory:
        args.append(f"--profile-directory={profile_directory}")
    args.append(url)
    try:
        subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=CREATE_NO_WINDOW)
        return True
    except OSError:
        return False


def default_browser_name() -> str:
    """读 Windows 默认浏览器（https 的 UserChoice）；读不到返回空串。"""
    if not IS_WINDOWS:
        return ""
    import winreg
    key_path = r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            prog_id, _kind = winreg.QueryValueEx(key, "ProgId")
    except OSError:
        return ""
    text = str(prog_id or "").strip()
    lowered = text.lower()
    for prefix, name in _PROGID_BROWSER_NAMES.items():
        if lowered.startswith(prefix):
            return name
    return text


def copy_text_to_clipboard(text: str) -> bool:
    """Windows 用自带的 clip.exe；它按 UTF-16LE 读入，中文不会乱码。"""
    try:
        completed = subprocess.run(
            ["clip.exe"], input=("﻿" + text).encode("utf-16-le"),
            timeout=5, check=False, creationflags=CREATE_NO_WINDOW,
        )
        return completed.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


# ── 防休眠：任务运行期间不让 Windows 因空闲睡眠 ─────────────────────────────
class WindowsPowerGuard:
    """与 ``subprocess.Popen`` 同样的 poll / terminate / wait / kill 接口。

    SetThreadExecutionState 只对调用它的线程生效，所以由一个守护线程持有，
    直到被守护的进程退出或被要求停止。
    """

    _ES_CONTINUOUS = 0x80000000
    _ES_SYSTEM_REQUIRED = 0x00000001
    _SYNCHRONIZE = 0x00100000
    _WAIT_TIMEOUT = 0x102

    def __init__(self, pid: int) -> None:
        self.pid = int(pid)
        self._stop = threading.Event()
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._run, name="fengling-power-guard", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        import ctypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        process = kernel.OpenProcess(self._SYNCHRONIZE, False, self.pid)
        try:
            kernel.SetThreadExecutionState(self._ES_CONTINUOUS | self._ES_SYSTEM_REQUIRED)
            while not self._stop.is_set():
                if process:
                    if kernel.WaitForSingleObject(process, 1000) != self._WAIT_TIMEOUT:
                        break
                elif self._stop.wait(1.0):
                    break
        finally:
            kernel.SetThreadExecutionState(self._ES_CONTINUOUS)
            if process:
                kernel.CloseHandle(process)
            self._done.set()

    def poll(self) -> Optional[int]:
        return 0 if self._done.is_set() else None

    def terminate(self) -> None:
        self._stop.set()

    kill = terminate

    def wait(self, timeout: Optional[float] = None) -> int:
        if not self._done.wait(timeout):
            raise subprocess.TimeoutExpired("power-guard", timeout or 0)
        return 0


# ── 读子进程管道：Windows 的 select 只认网络连接，不认管道 ───────────────────
class _PipeKey:
    __slots__ = ("fileobj", "data")

    def __init__(self, fileobj: Any) -> None:
        self.fileobj = fileobj
        self.data = b""


class _WindowsPipeSelector:
    """只实现本项目用到的 register / unregister / select / get_map / close。

    每个登记的管道由一个后台线程读取；select 返回的 key.data 就是读到的数据，
    读到结尾时 data 为 b""，与 ``os.read`` 在结尾返回 b"" 的约定一致。
    """

    _EOF = object()

    def __init__(self) -> None:
        import queue
        self._queue: "queue.Queue[tuple[Any, Any]]" = queue.Queue()
        self._map: dict[int, _PipeKey] = {}
        self._held: list[tuple[Any, Any]] = []

    def register(self, fileobj: Any, events: int, data: Any = None) -> _PipeKey:
        key = _PipeKey(fileobj)
        self._map[id(fileobj)] = key
        descriptor = fileobj.fileno()

        def pump() -> None:
            try:
                while True:
                    chunk = os.read(descriptor, 65536)
                    if not chunk:
                        break
                    self._queue.put((fileobj, chunk))
            except OSError:
                pass
            finally:
                self._queue.put((fileobj, self._EOF))

        threading.Thread(target=pump, name="fengling-pipe-reader", daemon=True).start()
        return key

    def unregister(self, fileobj: Any) -> None:
        self._map.pop(id(fileobj), None)

    def get_map(self) -> dict[int, _PipeKey]:
        return dict(self._map)

    def select(self, timeout: Optional[float] = None) -> list[tuple[_PipeKey, int]]:
        import queue
        if self._held:
            item = self._held.pop(0)
        else:
            try:
                item = self._queue.get(timeout=timeout)
            except queue.Empty:
                return []
        fileobj, chunk = item
        key = self._map.get(id(fileobj))
        if key is None:
            return []
        if chunk is self._EOF:
            key.data = b""
            return [(key, 1)]
        parts = [chunk]
        while True:
            try:
                more = self._queue.get_nowait()
            except queue.Empty:
                break
            if more[0] is not fileobj or more[1] is self._EOF:
                self._held.append(more)
                break
            parts.append(more[1])
        key.data = b"".join(parts)
        return [(key, 1)]

    def close(self) -> None:
        self._map.clear()


def pipe_selector() -> Any:
    """Mac 原样返回 ``selectors.DefaultSelector()``。"""
    if IS_WINDOWS:
        return _WindowsPipeSelector()
    import selectors
    return selectors.DefaultSelector()


def read_selected(key: Any, size: int = 65536) -> bytes:
    """读 select 选中的管道。Mac 原样 ``os.read(key.fileobj.fileno(), size)``。"""
    if IS_WINDOWS:
        return key.data
    return os.read(key.fileobj.fileno(), size)


# ── Windows 代理 / VPN 排障摘要（只给布尔量和计数，不读地址和名字）──────────
def windows_proxy_summary_text() -> str:
    """把 Windows「Internet 设置」里的代理开关写成和 macOS ``scutil --proxy`` 同样的
    ``键 : 1`` 形式，调用方原来的解析代码不用改。"""
    if not IS_WINDOWS:
        return ""
    import winreg
    enabled = False
    server = ""
    auto_config = False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings") as key:
            try:
                enabled = bool(int(winreg.QueryValueEx(key, "ProxyEnable")[0]))
            except (OSError, ValueError, TypeError):
                enabled = False
            try:
                server = str(winreg.QueryValueEx(key, "ProxyServer")[0] or "")
            except OSError:
                server = ""
            try:
                auto_config = bool(str(winreg.QueryValueEx(key, "AutoConfigURL")[0] or "").strip())
            except OSError:
                auto_config = False
    except OSError:
        return ""
    lowered = server.lower()
    per_scheme = "=" in lowered
    http = enabled and bool(server) and (not per_scheme or "http=" in lowered)
    https = enabled and bool(server) and (not per_scheme or "https=" in lowered)
    socks = enabled and "socks=" in lowered
    return "".join(f"{name} : {1 if value else 0}\n" for name, value in (
        ("HTTPEnable", http), ("HTTPSEnable", https), ("SOCKSEnable", socks),
        ("ProxyAutoConfigEnable", auto_config),
    ))


_VPN_ADAPTER_HINTS = ("wintun", "tap-windows", "wireguard", "vpn", "sing-box", "clash",
                      "meta tunnel", "tun2socks", "openvpn", "zerotier", "tailscale")


def windows_vpn_summary_text() -> str:
    """数正在工作的 VPN 类网卡，按 macOS ``scutil --nc list`` 的「* (Connected)」写出。"""
    if not IS_WINDOWS:
        return ""
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    powershell = Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    command = ("Get-NetAdapter | Where-Object { $_.Status -eq 'Up' } | "
               "ForEach-Object { $_.InterfaceDescription + '|' + $_.Name }")
    try:
        completed = subprocess.run(
            [str(powershell) if powershell.exists() else "powershell",
             "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=5, check=False, creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    count = sum(1 for line in (completed.stdout or "").splitlines()
                if any(hint in line.lower() for hint in _VPN_ADAPTER_HINTS))
    return "* (Connected)\n" * count
