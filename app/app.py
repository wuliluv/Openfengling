#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""风聆Studio（Mac 上传器）—— 独立「单曲上传到 Suno」桌面应用。

形态：pywebview 原生窗口（WKWebView）；邮箱登录走内置窗，Google 登录走 Chrome / Edge。
- 同进程内起 engine/web_app.py 的本地服务（默认端口 23940，体验版构建可固化其它端口）
- 主窗口加载该界面；Google 登录由“风聆Studio 登录助手”安全连接当前浏览器账号

内置登录（替代旧 Chrome 扩展）：
- 点「登录 Suno」→ 弹出 App 自己的 suno.com 窗口，用户邮箱登录一次
- App 用 evaluate_js 调 window.Clerk.session.getToken()，并用 get_cookies 读 HttpOnly
  的 __session 兜底，拿到 Suno JWT（有效期以 exp 为准）
- 把 token POST 到本机引擎 /suno-token（复用扩展原来的规范写入路径）
- 登录窗登录后隐藏保活；根据实际有效期刷新，失败时提示重新连接
"""
import os
import sys
sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
import time
import json
import base64
import hashlib
import shutil
import subprocess
import threading
import urllib.parse
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional

HERE = Path(__file__).resolve().parent
ENGINE_DIR = HERE / "engine"
# 所有渠道差异只允许从 build_config → channel_config 进入运行时。
if str(ENGINE_DIR) not in sys.path:
    sys.path.insert(0, str(ENGINE_DIR))

import channel_config  # noqa: E402
import platform_compat as compat  # noqa: E402
import ui_identity  # noqa: E402
import suno_session  # noqa: E402

channel_config.apply_environment()

APP_NAME = "风聆Studio"
BASE_DATA_ROOT = channel_config.BASE_DATA_ROOT
DATA_ROOT = channel_config.DATA_ROOT
PRIVATE_LICENSE_API_URL = channel_config.LICENSE_API_URL
# 所有引擎模块统一使用风聆Studio自己的数据目录，避免卡密落到旧版目录。
# DMG 一键安装会由安装页进程拉起 /Applications 中的新副本；该子进程会继承
# 安装页环境。这里必须强制覆盖，不能用 setdefault，否则历史构建遗留的
# SUNO_APP_ROOT 会让自动拉起的新版本短暂读不到原卡密，只有重开后才恢复。
os.environ["SUNO_APP_ROOT"] = str(DATA_ROOT)
os.environ["SUNO_LICENSE_API_URL"] = PRIVATE_LICENSE_API_URL
AUTH_SCOPE = channel_config.AUTH_SCOPE
AUTH_DIR = channel_config.AUTH_DIR
TOKEN_FILE = AUTH_DIR / "current_browser_token.json"
TOKEN_CAPTURE_BLOCK_FILE = AUTH_DIR / "token_capture_block.json"
BROWSER_BRIDGE_FILE = AUTH_DIR / "browser-bridge.json"
IN_APP_SECRET_FILE = AUTH_DIR / "in-app-secret"
AUTH_SECURITY_MARKER = AUTH_DIR / "security-v1.3.json"
WEBVIEW_STORAGE = channel_config.WEBVIEW_STORAGE
os.environ["SUNO_TOKEN_FILE"] = str(TOKEN_FILE)

import manual_upgrade  # noqa: E402  启动最早阶段只依赖标准库
import installed_integrity  # noqa: E402
import login_security  # noqa: E402


def _secure_auth_migration_once() -> bool:
    """1.3 首次启动时清除旧版不可验证的登录态；卡密和上传历史不受影响。"""
    try:
        marker = json.loads(AUTH_SECURITY_MARKER.read_text(encoding="utf-8"))
        if isinstance(marker, dict) and int(marker.get("schema") or 0) >= 3:
            return False
    except Exception:
        pass
    legacy_shared_auth = (
        DATA_ROOT / "evidence/network/current_browser_token.json",
        DATA_ROOT / "evidence/network/token_capture_block.json",
        DATA_ROOT / "auth/browser_bridge.json",
        DATA_ROOT / "auth/in_app_bridge_secret",
        DATA_ROOT / "auth/browser-bridge.json",
        DATA_ROOT / "auth/in-app-secret",
    )
    for path in (TOKEN_FILE, BROWSER_BRIDGE_FILE, IN_APP_SECRET_FILE, *legacy_shared_auth):
        try:
            path.unlink()
        except FileNotFoundError:
            pass
    for storage in (WEBVIEW_STORAGE, DATA_ROOT / "webview"):
        if storage.exists():
            shutil.rmtree(storage)
            if storage.exists():
                raise RuntimeError("旧 Suno 登录缓存未能安全清除，请重启电脑后再打开 1.3。")
    login_security.write_private_json(
        TOKEN_CAPTURE_BLOCK_FILE,
        {"blockedAt": int(time.time()), "reason": "security-upgrade-1.3"},
    )
    login_security.write_private_json(
        AUTH_SECURITY_MARKER,
        {"schema": 3, "migratedAt": int(time.time()), "version": "1.3"},
    )
    return True


def _build_default_port() -> str:
    # [2026-07-20 端口固化] 默认端口读 engine/build_config.py 的 BUILD_DEFAULT_PORT
    # （各正式分发系列有独立端口，体验版另行注入）；JINYIN_PORT 仍优先。
    return str(channel_config.DEFAULT_PORT)


# 独立端口（不与索引台的 23923 抢，避免复用到索引台的旧引擎/旧界面）
PORT = int(os.environ.get("JINYIN_PORT") or _build_default_port())
BASE_URL = f"http://127.0.0.1:{PORT}"


def _set_runtime_port(port: int) -> None:
    """端口协商后统一修改环境和本进程 URL；必须在 import web_app 前调用。"""
    global PORT, BASE_URL
    PORT = int(port)
    BASE_URL = f"http://127.0.0.1:{PORT}"
    os.environ["JINYIN_PORT"] = str(PORT)


def _current_app_bundle() -> Optional[Path]:
    return manual_upgrade.enclosing_app_bundle(Path(sys.executable), Path(__file__))


def _native_icon_path() -> Optional[str]:
    """Use our own icon for the running Cocoa app, not Python's process icon.

    Packaged Resources and source trials share the same checked-in artwork.
    Missing artwork must not prevent users from opening an otherwise valid app.
    """
    names = ("AppIcon.ico",) if compat.IS_WINDOWS else ("AppIcon.icns",)
    for candidate in [base / name for name in names for base in (HERE, HERE / "assets")]:
        if candidate.is_file():
            return str(candidate)
    return None


def _current_version(app_bundle: Optional[Path] = None) -> str:
    if app_bundle:
        version = manual_upgrade.bundle_version(app_bundle)
        if version:
            return version
    try:
        source = (ENGINE_DIR / "web_app.py").read_text(encoding="utf-8")
        import re
        match = re.search(r'^APP_VERSION\s*=\s*["\']([^"\']+)', source, re.M)
        if match:
            return match.group(1)
    except Exception:
        pass
    return "0.0.0"

# 页面里异步吐 Clerk token：kick 一次 → 下一拍读 window.__probeTok
KICK_JS = r"""
(function(){
  var seq = (Number(window.__probeSeq) || 0) + 1;
  window.__probeSeq = seq;
  window.__probeTok = '';
  window.__probeState = 'pending';
  try{
    if (window.Clerk && window.Clerk.session && window.Clerk.session.getToken){
      window.Clerk.session.getToken({skipCache:true})
        .then(function(t){
          if (window.__probeSeq === seq) {
            window.__probeTok = t || '';
            window.__probeState = 'done';
          }
        })
        .catch(function(e){
          if (window.__probeSeq === seq) {
            window.__probeTok = '';
            window.__probeState = 'error';
          }
        });
    } else {
      window.__probeState = 'no-clerk';
    }
  } catch(e){ window.__probeState = 'error'; }
  return seq;
})()
"""


def _status_info() -> dict:
    try:
        with manual_upgrade.loopback_open(BASE_URL + "/api/status", timeout=1.2) as resp:
            if resp.status != 200:
                return {}
            data = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _runtime_identity_info(port: Optional[int] = None) -> dict:
    """只读当前监听进程在内存中的构建身份。

    不从磁盘上的 .app 反查指纹：同版本热修覆盖安装后，旧进程的磁盘
    路径已经指向新文件，只有运行进程自己报告才能防止静默附着旧引擎。
    """
    return manual_upgrade.probe_runtime_identity(int(port or PORT), timeout=1.2)


def _same_runtime_build(identity: dict) -> bool:
    expected = str(channel_config.RUNTIME_BUILD_FINGERPRINT or "").strip()
    actual = str((identity or {}).get("runtimeBuildFingerprint") or "").strip()
    return bool(expected and actual and expected == actual)


def start_engine(attach_existing: bool = False):
    """同进程起引擎服务；已有实例则复用。返回 server 或 None。"""
    os.environ["JINYIN_PORT"] = str(PORT)
    if attach_existing:
        info = _status_info()
        decision = manual_upgrade.decide_port_owner(info, _current_version(_current_app_bundle()))
        current_app = _current_app_bundle()
        expected_family = manual_upgrade.bundle_family(current_app) if current_app else ""
        identity = _runtime_identity_info()
        if (
            decision.action not in {"same", "newer"}
            or not manual_upgrade.validated_listener_pid(PORT, info, expected_family=expected_family)
            or (decision.action == "same" and not _same_runtime_build(identity))
        ):
            raise RuntimeError("正在运行的软件无法确认身份，已停止连接。")
        return None
    import web_app  # noqa: E402  (engine/web_app.py)
    try:
        server = web_app.run_server_background()
    except OSError:
        # 两个新版几乎同时启动时，可能都先看到端口空闲；只允许赢家绑定，
        # 另一方在确认赢家版本、签名、包路径和安装家族后才安全附着。
        raced = _status_info()
        current_app = _current_app_bundle()
        expected_family = manual_upgrade.bundle_family(current_app) if current_app else ""
        if not (
            str(raced.get("appVersion") or "") == web_app.APP_VERSION
            and int(raced.get("engineProtocol") or 0) == 2
            and _same_runtime_build(_runtime_identity_info())
            and manual_upgrade.validated_listener_pid(
                PORT, raced, expected_family=expected_family
            )
        ):
            raise
        server = None
    web_app.set_token_refresh_callback(_refresh_active_token)
    web_app.set_token_disconnect_callback(_disconnect_login_state)
    web_app.set_login_cancel_callback(_cancel_login_operations)
    for _ in range(60):
        info = _runtime_identity_info()
        current_app = _current_app_bundle()
        expected_family = manual_upgrade.bundle_family(current_app) if current_app else ""
        if (
            str(info.get("appVersion") or "") == web_app.APP_VERSION
            and int(info.get("engineProtocol") or 0) == 2
            and _same_runtime_build(info)
            and (
                server is not None
                or manual_upgrade.validated_listener_pid(
                    PORT, info, expected_family=expected_family
                )
            )
        ):
            break
        time.sleep(0.2)
    else:
        # Do not leave this failed startup's own listener behind. A later
        # installation must not attach to a half-started process.
        if server is not None:
            web_app.shutdown_owned_server(server)
        if not info:
            raise manual_upgrade.StartupError(
                "STARTUP_LOCAL_UNREACHABLE",
                "软件暂时无法连接本机后台。请重新打开风聆；若仍失败，请复制排障信息联系客服。请勿先关闭 VPN 或远程连接，以免远程协助断开。",
            )
        raise manual_upgrade.StartupError(
            "STARTUP_BUILD_MISMATCH",
            "窗口与后台的软件版本不一致。请重新打开新版安装包，点击“自动安装并打开”修复。",
        )
    return server


def _show_startup_failure(exc: Exception, version: str) -> None:
    """Available before the main/activation page exists; allowlisted fields only."""
    import platform
    import uuid
    code = getattr(exc, "code", "STARTUP_FAILED")
    if code not in {"STARTUP_LOCAL_UNREACHABLE", "STARTUP_BUILD_MISMATCH"}:
        code = "STARTUP_FAILED"
    # Even UpgradeError can wrap a raw filesystem/signature exception. Neither
    # the native dialog nor the copyable report may render exception text.
    message = {
        "STARTUP_LOCAL_UNREACHABLE": "软件暂时无法连接本机后台。请重新打开风聆；若仍失败，请复制排障信息联系客服。请勿先关闭 VPN 或远程连接，以免远程协助断开。",
        "STARTUP_BUILD_MISMATCH": "窗口与后台的软件版本不一致。请重新打开新版安装包，点击“自动安装并打开”修复。",
    }.get(code, "软件启动没有完成。请重新打开新版安装包，点击“自动安装并打开”；若仍失败，请复制排障信息联系客服。")
    report = "\n".join([
        "风聆Studio 启动排障信息", f"版本：{version}",
        f"芯片：{platform.machine()}",
        (f"系统：{compat.os_version_text()}" if compat.IS_WINDOWS else f"macOS：{platform.mac_ver()[0]}"),
        f"错误代码：{code}", f"请求编号：{uuid.uuid4().hex[:12].upper()}",
        "阶段：打开软件 / 本机后台自检", "请将这段信息发给风聆智能客服。",
    ])
    if compat.IS_WINDOWS:
        if _windows_message_box("风聆Studio 无法启动", message + "\n\n点「是」复制排障信息，发给客服。",
                                critical=True, yes_no=True):
            compat.copy_text_to_clipboard(report)
        return
    script = '''on run argv
set resultDialog to display dialog (item 1 of argv) with title "风聆Studio 无法启动" buttons {"好", "复制排障信息"} default button "复制排障信息"
if button returned of resultDialog is "复制排障信息" then
set the clipboard to (item 2 of argv)
end if
end run'''
    _run_dialog(script, message, report)


def _run_dialog(script: str, *arguments: str, timeout: int = 30) -> str:
    script, arguments = ui_identity.dialog(script, arguments)
    try:
        proc = subprocess.run(
            ["/usr/bin/osascript", "-e", script, *[str(value) for value in arguments]],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except Exception:
        return ""


def _windows_message_box(title: str, message: str, *, critical: bool = False, yes_no: bool = False) -> bool:
    """Windows 原生提示框（置顶）。yes_no=True 时返回是否点了「是」。"""
    try:
        import ctypes
        flags = 0x00040000 | 0x00010000  # MB_TOPMOST | MB_SETFOREGROUND
        flags |= 0x10 if critical else 0x40  # MB_ICONERROR / MB_ICONINFORMATION
        flags |= 0x4 if yes_no else 0x0  # MB_YESNO / MB_OK
        title = ui_identity.title(title) if hasattr(ui_identity, "title") else title
        return ctypes.windll.user32.MessageBoxW(None, str(message), str(title), flags) == 6
    except Exception:
        return False


def _show_message(title: str, message: str, critical: bool = False) -> None:
    if compat.IS_WINDOWS:
        _windows_message_box(title, message, critical=critical)
        return
    style = "as critical" if critical else "as informational"
    script = (
        "on run argv\n"
        f'display alert (item 1 of argv) message (item 2 of argv) {style}\n'
        "end run"
    )
    _run_dialog(script, title, message)


def _confirm_takeover(version: str, *, same_version_build: bool = False) -> bool:
    detail = (
        "检测到同版本的旧后台仍在运行。为确保本次修复生效，需要先关闭它。"
        if same_version_build else
        f"检测到老版本 {version} 正在运行，你现在看到的是老版本界面。"
    )
    script = '''on run argv
set resultDialog to display dialog (item 1 of argv) ¬
  with title "需要关闭老版本" buttons {"取消", "关闭老版本并启动新版本"} default button "关闭老版本并启动新版本" cancel button "取消"
return button returned of resultDialog
end run'''
    return _run_dialog(script, detail) == "关闭老版本并启动新版本"


def _negotiate_verified_runtime(port: int, status: dict, current_version: str,
                               expected_family: str, *, identity: Optional[dict] = None) -> tuple[bool, bool]:
    """Use the same takeover policy for a verified default or fallback listener."""
    decision = manual_upgrade.decide_port_owner(status, current_version)
    same_build = decision.action == "same" and _same_runtime_build(
        identity if identity is not None else _runtime_identity_info(port))
    if same_build or decision.action == "newer":
        if decision.action == "newer":
            _show_message("已打开更新版本", f"检测到更新版本 {decision.display_version} 正在运行，将直接打开该版本。")
        if port != PORT:
            _set_runtime_port(port)
        return True, True
    if decision.action not in {"same", "older"}:
        raise RuntimeError("无法确认正在运行的软件，请稍后重新打开风聆Studio。")
    if not _confirm_takeover(decision.display_version, same_version_build=decision.action == "same"):
        return False, False
    if not manual_upgrade.close_existing_instance(port, status, expected_family=expected_family):
        raise RuntimeError("无法安全关闭旧后台。请用 Command+Q 退出所有风聆Studio窗口后重试。")
    if not manual_upgrade.wait_for_port_release(port, timeout=8):
        raise RuntimeError("旧后台仍在运行。请用 Command+Q 退出后重试。")
    if port != PORT:
        _set_runtime_port(port)
    return True, False


def _negotiate_startup(current_version: str, current_app: Optional[Path]) -> tuple[bool, bool]:
    """返回 (继续启动, 是否附着已有引擎)。"""
    marker = manual_upgrade.read_restart_marker(current_version, PORT, current_app)
    if marker:
        # 自动更新 helper 自己负责关旧版、替换和回滚；这里只等待，绝不重复夺权。
        deadline = time.time() + 15
        while time.time() < deadline and not manual_upgrade.port_is_free(PORT):
            info = _status_info()
            decision = manual_upgrade.decide_port_owner(info, current_version)
            expected_family = manual_upgrade.bundle_family(current_app) if current_app else ""
            if decision.action == "same" and manual_upgrade.validated_listener_pid(
                PORT, info, expected_family=expected_family
            ) and _same_runtime_build(_runtime_identity_info()):
                return True, True
            time.sleep(0.25)
        if manual_upgrade.port_is_free(PORT):
            return True, False
        raise RuntimeError("更新正在完成，请稍等片刻后重新打开风聆Studio。")

    # An earlier launch may have moved away from an unrelated port occupant.
    # Only inspect our private runtime records and still revalidate the live
    # listener's family, signature, PID and in-memory build before reuse.
    expected_family = manual_upgrade.bundle_family(current_app) if current_app else ""
    if expected_family:
        for record in sorted(manual_upgrade.RUNTIME_ROOT.glob("instance-*.json")):
            try:
                candidate = int(record.stem.removeprefix("instance-"))
            except ValueError:
                continue
            if candidate == PORT or not (manual_upgrade.FALLBACK_PORT_START <= candidate <= manual_upgrade.FALLBACK_PORT_END):
                continue
            identity = _runtime_identity_info(candidate)
            if (manual_upgrade.decide_port_owner(identity, current_version).action != "other"
                    and manual_upgrade.validated_listener_pid(candidate, identity, expected_family=expected_family)):
                return _negotiate_verified_runtime(candidate, identity, current_version,
                    expected_family, identity=identity)
    if manual_upgrade.port_is_free(PORT):
        return True, False
    status = _status_info()
    decision = manual_upgrade.decide_port_owner(status, current_version)
    expected_family = manual_upgrade.bundle_family(current_app) if current_app else ""
    trusted_listener = manual_upgrade.validated_listener_pid(
        PORT, status, expected_family=expected_family
    )
    if decision.action != "other" and not trusted_listener:
        decision = manual_upgrade.PortDecision("other", reason="listener-not-trusted")
    if decision.action != "other":
        return _negotiate_verified_runtime(PORT, status, current_version, expected_family)

    # 占用者无法证明是风聆后端：绝不结束，退避到独立端口继续启动。
    fallback_start = manual_upgrade.FALLBACK_PORT_START
    fallback_end = manual_upgrade.FALLBACK_PORT_END
    _set_runtime_port(manual_upgrade.choose_fallback_port(fallback_start, fallback_end))
    return True, False


def _retire_legacy_port_instances(current_app: Optional[Path]) -> str:
    """关闭同系列旧端口实例，并返回可用于一次性迁移的已验证家族。"""
    if not current_app:
        return ""
    expected_family = manual_upgrade.bundle_family(current_app)
    if not expected_family:
        return ""
    verified_legacy_family = ""
    for legacy_port in channel_config.LEGACY_PORTS:
        if int(legacy_port) == int(PORT) or manual_upgrade.port_is_free(legacy_port):
            continue
        status = manual_upgrade.probe_status(legacy_port)
        if not manual_upgrade.validated_listener_pid(
            legacy_port, status, expected_family=expected_family
        ):
            # 可能是另一分发系列或其它程序；绝不结束。
            continue
        if not manual_upgrade.close_existing_instance(
            legacy_port, status, expected_family=expected_family
        ):
            raise RuntimeError("检测到旧版本仍在运行，但无法安全关闭。请稍后重新打开软件。")
        verified_legacy_family = expected_family
    return verified_legacy_family


def _migrate_scoped_channel_data(previous_family: str) -> dict:
    """有同安装家族证明时，才从历史共享目录迁移必要数据。

    卡密复制前必须在当前构建锁定的唯一授权服务校验通过；这使
    另一套卡密即使意外留在旧目录中，也不会被带入当前系列。
    """
    result = {"attempted": False, "licenseMigrated": False, "historyMigrated": False}
    try:
        if DATA_ROOT.resolve() == BASE_DATA_ROOT.resolve():
            return result
        marker = DATA_ROOT / "migration" / "legacy-shared-v1.json"
        marker_data = {}
        try:
            marker_data = json.loads(marker.read_text(encoding="utf-8"))
        except Exception:
            pass
        if marker_data:
            if not marker_data.get("eligible") or not marker_data.get("licensePending"):
                return result
        elif not previous_family or previous_family != channel_config.INSTALL_FAMILY:
            return result
        result["attempted"] = True
        DATA_ROOT.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(DATA_ROOT, 0o700)
        except OSError:
            pass

        source_history = BASE_DATA_ROOT / "upload_history.json"
        target_history = DATA_ROOT / "upload_history.json"
        if source_history.is_file() and not target_history.exists():
            shutil.copy2(source_history, target_history)
            os.chmod(target_history, 0o600)
            result["historyMigrated"] = True

        source_license = BASE_DATA_ROOT / "license.json"
        target_license = DATA_ROOT / "license.json"
        license_pending = False
        if source_license.is_file() and not target_license.exists():
            try:
                candidate = json.loads(source_license.read_text(encoding="utf-8-sig"))
                key = str(candidate.get("license_key") or "").strip().upper()
                import license_client as scoped_license_client  # noqa: E402
                if key and scoped_license_client.looks_like_key(key):
                    verified = scoped_license_client._post_license(
                        "/api/verify", scoped_license_client._payload(key)
                    )
                    if verified.get("ok"):
                        shutil.copy2(source_license, target_license)
                        os.chmod(target_license, 0o600)
                        result["licenseMigrated"] = True
            except Exception as exc:
                # 只有网络不通时保留一次性迁移资格，下次启动重试；
                # 卡密属于另一服务或已无效则立即终止，不反复发送。
                license_pending = (
                    str(getattr(exc, "error_code", "") or "") == "network_unreachable"
                )
        login_security.write_private_json(marker, {
            "schema": 1,
            "eligible": True,
            "migratedAt": int(time.time()),
            "licenseMigrated": result["licenseMigrated"],
            "historyMigrated": result["historyMigrated"],
            "licensePending": license_pending,
        })
    except Exception:
        pass
    return result


def _offer_old_copy_cleanup(current_app: Optional[Path], current_version: str) -> None:
    if not current_app or _native_closing.is_set():
        return
    copies = manual_upgrade.scan_older_copies(current_app, current_version)
    if not copies or _native_closing.is_set():
        return
    rows = "\n".join(f"• {item.display_path} · v{item.version}" for item in copies)
    script = '''on run argv
set resultDialog to display dialog ("发现以下其他风聆Studio副本：\n\n" & (item 1 of argv) & "\n\n请先核对版本和位置。只有您确认后才会移入废纸篓，不会直接删除。") ¬
  with title "检查其他副本" buttons {"全部保留", "移入废纸篓"} default button "全部保留" cancel button "全部保留"
return button returned of resultDialog
end run'''
    if not _native_closing.is_set() and _run_dialog(script, rows) == "移入废纸篓" and not _native_closing.is_set():
        try:
            manual_upgrade.trash_app_copies(copies)
        except Exception as exc:
            if not _native_closing.is_set():
                _show_message("未能清理其他副本", str(exc), critical=True)


def _scan_old_copies_after_ready(current_app: Optional[Path], current_version: str) -> None:
    """Optional cleanup must never delay the main window or installation health."""
    if not current_app:
        return
    while not _native_window_ready.wait(.25):
        if _native_closing.is_set():
            return
    if not _native_closing.is_set():
        try:
            _offer_old_copy_cleanup(current_app, current_version)
        except Exception:
            # An optional scan failure must not close a healthy main window.
            pass


INSTALL_PAGE_HTML = r'''<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>安装风聆Studio</title><style>
*{box-sizing:border-box}body{margin:0;font-family:-apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif;color:#24243a;
background:linear-gradient(135deg,#edf5ff,#fff0f8);min-height:100vh;display:grid;place-items:center;padding:20px 0}.card{width:min(620px,92vw);
background:rgba(255,255,255,.9);border:1px solid rgba(255,255,255,.8);border-radius:28px;padding:28px;box-shadow:0 24px 70px rgba(85,73,160,.18);text-align:center}
.icon{width:72px;height:72px;margin:0 auto 20px;border-radius:20px;display:grid;place-items:center;color:white;font-size:34px;font-weight:700;
background:linear-gradient(135deg,#278dff,#7d36f2 55%,#ed168d)}h1{font-size:30px;margin:0 0 14px}p{color:#66677d;line-height:1.75;margin:0 0 28px}
button{width:100%;border:0;border-radius:14px;padding:15px 20px;font-size:16px;font-weight:700;cursor:pointer}.primary{color:white;background:linear-gradient(90deg,#248eff,#7338f3,#e7168e);box-shadow:0 10px 28px rgba(110,55,225,.25)}
.note{margin:18px 0 0;padding:14px 16px;border-radius:14px;background:#f7f6fb;color:#595a70;line-height:1.65}.status{min-height:26px;margin-top:18px;color:#5f45c8}
button:disabled{cursor:wait;opacity:.75}.warning{font-size:13px;color:#775d33;margin:12px 0 16px;line-height:1.6}
.install-progress{margin:18px 0 0;padding:16px;border:1px solid #ddd5fb;border-radius:16px;background:#f8f6ff;text-align:left}.install-progress[hidden]{display:none}
.progress-heading{font-size:16px;font-weight:750;color:#3f277e}.progress-track,.progress-labels{display:grid;grid-template-columns:repeat(6,minmax(0,1fr));gap:5px;margin-top:12px}
.progress-track span{height:9px;border-radius:5px;background:#dedce8;position:relative;overflow:hidden}.progress-track .done{background:linear-gradient(90deg,#2589f3,#8352ed)}
.progress-track .active{background:#bdb2ed}.progress-track .active:after{content:"";position:absolute;inset:0;background:linear-gradient(90deg,transparent,#7550d9,transparent);animation:install-working 1.4s ease-in-out infinite;transform:translateX(-100%)}
.progress-track .failed{background:#c74659}.progress-labels{margin-top:7px;font-size:12px;color:#68677c;text-align:center}.progress-labels .active{color:#55349f;font-weight:750}.progress-labels .failed{color:#a32f41;font-weight:750}
.progress-hint{margin-top:10px;font-size:12px;line-height:1.5;color:#68677c}.install-progress.failed{border-color:#e6a9b3;background:#fff5f6}.install-progress.failed .progress-heading{color:#a32f41}
@keyframes install-working{to{transform:translateX(100%)}}@media(prefers-reduced-motion:reduce){.progress-track .active:after{animation:none;transform:none;background:#7550d9}}
@media(max-height:680px){.card{padding:22px}.icon{width:48px;height:48px;font-size:26px;margin-bottom:12px;border-radius:14px}h1{font-size:26px}p{font-size:14px;margin-bottom:12px}.note{font-size:13px;margin-top:12px;padding:10px 12px}.status{font-size:14px}}
</style></head><body><main class="card"><div class="icon">风</div><h1>只差一步：自动安装</h1>
<p>请直接点击下方按钮。软件会自动安装到“应用程序”、安全退出旧版并打开正式版本；卡密和上传历史会保留。如果 macOS 弹出确认，请点“打开”并稍候。</p>
<div class="warning">新版准备完成后，会中断旧版中尚未完成的上传和下载。已完成的歌曲、下载文件、有效卡密和历史记录不会因此删除。</div>
<button id="install" class="primary" onclick="doInstall()">自动安装并打开风聆Studio</button>
<section id="install-progress" class="install-progress" hidden aria-labelledby="progress-heading">
<div id="progress-heading" class="progress-heading">正在检查安装条件</div>
<div id="progress-track" class="progress-track" role="progressbar" aria-label="安装步骤" aria-valuemin="0" aria-valuemax="6" aria-valuenow="0"><span></span><span></span><span></span><span></span><span></span><span></span></div>
<div id="progress-labels" class="progress-labels" aria-hidden="true"><span>检查</span><span>准备</span><span>接管</span><span>安装</span><span>启动</span><span>收尾</span></div>
<div id="progress-hint" class="progress-hint">按实际安装步骤推进；当前步骤仍在处理，请不要关闭窗口或重复安装。</div></section>
<div class="note">无需拖动图标。安装完成后，这个窗口会自动关闭。以后请从“应用程序”或“启动台”打开；再次双击这个安装包里的图标，也能打开已经装好的版本。</div>
<div id="status" class="status" role="status" aria-live="polite"></div>
<button id="copy" class="note" onclick="copyReport()" hidden>复制安装排障信息</button></main>
<script>
async function copyReport(){try{const r=await window.pywebview.api.copy_diagnostics();document.getElementById('copy').textContent=r.ok?'已复制，请发给风聆智能客服':'复制失败，请截图发给客服';}catch(_){document.getElementById('copy').textContent='复制失败，请截图发给客服';}}
function renderInstallProgress(p){
if(!p)return;const panel=document.getElementById('install-progress'),track=document.getElementById('progress-track'),labels=document.getElementById('progress-labels');
const complete=p.state==='complete',failed=p.state==='failed',count=complete?6:Math.max(0,Math.min(5,Number(p.completedSteps)||0));
panel.hidden=false;panel.className='install-progress'+(failed?' failed':'');document.getElementById('progress-heading').textContent=p.label||'正在安装';
track.setAttribute('aria-valuenow',String(count));track.setAttribute('aria-valuetext',p.label||'正在安装');
Array.from(track.children).forEach((part,i)=>{part.className=i<count?'done':(!complete&&i===count?(failed?'failed':'active'):'');labels.children[i].className=i===count&&!complete?(failed?'failed':'active'):'';});
document.getElementById('progress-hint').textContent=complete?'安装与启动检查均已完成，即将进入风聆Studio。':failed?'安装未完成。请查看下方原因；可重试，或复制排障信息联系客服。':'按实际安装步骤推进；当前步骤仍在处理，请不要关闭窗口或重复安装。';
}
async function doInstall(){const b=document.getElementById('install'),s=document.getElementById('status');if(b.disabled)return;b.disabled=true;b.textContent='正在安装…';s.textContent='正在检查安装条件，旧版本暂不退出…';document.getElementById('copy').hidden=true;let polling=false,active=true,lastProgress={state:'running',completedSteps:0,label:'步骤 1/6 · 检查安装条件'};renderInstallProgress(lastProgress);
const poll=setInterval(async()=>{if(polling||!active)return;polling=true;try{const p=await window.pywebview.api.status();if(active){s.textContent=p.message;if(p.progress){lastProgress=p.progress;renderInstallProgress(lastProgress);}}}catch(_){}finally{polling=false;}},500);
try{const r=await window.pywebview.api.install();active=false;if(r&&r.progress)lastProgress=r.progress;if(r&&r.ok){s.textContent=r.message||'安装完成，正在打开应用程序里的正式版本…';b.textContent='安装完成';renderInstallProgress({state:'complete',completedSteps:6,label:'安装完成 · 启动检查已通过'});}else{throw new Error((r&&r.message)||'安装失败');}}
catch(e){active=false;s.textContent=String(e.message||e);b.disabled=false;b.textContent='重新安装';document.getElementById('copy').hidden=false;renderInstallProgress({...lastProgress,state:'failed',label:'安装未完成 · '+(lastProgress.label||'请查看原因')});}finally{active=false;clearInterval(poll);}}
</script></body></html>'''


def _install_candidate_ports(default_port: int) -> list[int]:
    """Return every port where an older same-family runtime may be hiding."""
    ports = {int(default_port)}
    ports.update(int(value) for value in channel_config.LEGACY_PORTS)
    ports.update(range(manual_upgrade.FALLBACK_PORT_START, manual_upgrade.FALLBACK_PORT_END + 1))
    return sorted(port for port in ports if 1 <= port <= 65535)


def _retire_install_runtime_instances(source_family: str, default_port: int) -> bool:
    """Stop verified same-family runtimes before replacing files.

    Unknown owners are left untouched, including on the default port. The new
    runtime negotiates a free fallback and health checks discover that listener.
    Explicit installation may interrupt upload/download jobs;
    another update's file-replacement transaction remains protected.
    """
    verified_family_seen = False
    for port in _install_candidate_ports(default_port):
        if manual_upgrade.port_is_free(port):
            continue
        status = manual_upgrade.probe_status(port)
        trusted = manual_upgrade.validated_listener_pid(
            port, status, expected_family=source_family
        )
        if not trusted:
            continue
        if not manual_upgrade.close_existing_instance(
            port, status, expected_family=source_family, interrupt_tasks=True
        ):
            raise manual_upgrade.UpgradeError(
                "检测到旧版本仍在运行，但无法安全关闭。请稍后重新安装。"
            )
        verified_family_seen = True
    return verified_family_seen


def _stop_verified_old_copy_processes(source_app: Path, current_version: str) -> int:
    """Stop stale UI-only processes that no longer own a backend port."""
    copies = manual_upgrade.scan_older_copies(source_app, current_version)
    copies.extend(manual_upgrade.running_install_copies(source_app, current_version))
    stopped = 0
    seen: set[Path] = set()
    for item in copies:
        if item.path in seen:
            continue
        seen.add(item.path)
        if not manual_upgrade.stop_processes_for_bundle(item.path, force=True):
            raise manual_upgrade.UpgradeError(
                "旧版本窗口仍在运行，无法安全完成替换。请关闭旧版窗口后重试。"
            )
        stopped += 1
    return stopped


def _cleanup_verified_old_copies(
    current_app: Path,
    current_version: str,
    additional_copies: Optional[list[manual_upgrade.AppCopy]] = None,
) -> dict:
    """Move verified same-family duplicates to Trash after the new app is healthy."""
    moved = 0
    skipped = 0
    copies = list(manual_upgrade.scan_older_copies(current_app, current_version))
    copies.extend(additional_copies or [])
    seen: set[str] = set()
    current_key = os.path.normcase(os.path.normpath(str(current_app.absolute())))
    for item in copies:
        key = os.path.normcase(os.path.normpath(str(item.path.absolute())))
        if key == current_key or key in seen or not item.path.exists():
            continue
        seen.add(key)
        try:
            if not manual_upgrade.stop_processes_for_bundle(item.path):
                skipped += 1
                continue
            manual_upgrade.move_to_trash(item.path)
            moved += 1
        except Exception:
            skipped += 1
    return {"moved": moved, "skipped": skipped}


def _bundle_runtime_port(app_path: Path, fallback: int) -> int:
    try:
        value = int(manual_upgrade.read_bundle_info(app_path).get("FenglingRuntimePort") or fallback)
        return value if 1024 <= value <= 65535 else int(fallback)
    except Exception:
        return int(fallback)


_INSTALL_FAILURE_HINTS = (
    ("安全验证", "gatekeeper"), ("签名校验", "codesign"), ("校验超时", "timeout"),
    ("不是官方签名", "team"), ("芯片架构", "arch"), ("版本不匹配", "version"),
)


def _install_failure_kind(exc: BaseException) -> str:
    """排障用：错误的类名 + 固定提示词 / errno，不带原文、路径或命令输出。"""
    kind = type(exc).__name__
    text = str(exc)
    hint = next((label for marker, label in _INSTALL_FAILURE_HINTS if marker in text), "")
    if isinstance(exc, OSError) and exc.errno:
        hint = hint or f"errno{exc.errno}"
    return f"{kind}:{hint}" if hint else kind


def _confirm_formal_install_switch() -> bool:
    """Confirm replacing another known official installation without naming editions."""
    script = '''on run argv
set resultDialog to display dialog "检测到本机已安装另一份正式版本。继续后会安全退出原版本并替换应用程序；卡密不会混用，安装后请使用本次提供的卡密激活。" ¬
  with title "切换正式版本" buttons {"取消", "继续安装"} default button "继续安装" cancel button "取消"
return button returned of resultDialog
end run'''
    return _run_dialog(script) == "继续安装"


def _install_progress(stage: str, error_code: str = "") -> dict:
    """Report completed milestones, never a time- or byte-based percentage."""
    steps = {
        "ready": (0, "等待开始安装"),
        "checking": (0, "检查安装条件"),
        "recovering": (0, "检查并恢复上次安装"),
        "rolling_back": (0, "安装未通过，正在恢复原版本"),
        "preparing": (1, "准备并校验新版文件"),
        "prepared": (1, "新版文件已准备并校验"),
        "stopping": (2, "安全退出旧版"),
        "swapping": (3, "安装到应用程序"),
        "opening": (4, "打开新版并自检"),
        "healthy": (5, "启动检查通过，正在收尾"),
        "complete": (5, "安装完成"),
    }
    completed, title = steps.get(stage, (0, "正在处理安装"))
    if stage == "complete" and not error_code:
        return {"state": "complete", "completedSteps": 6, "label": "安装完成 · 启动检查已通过"}
    state = "failed" if error_code else ("ready" if stage == "ready" else "running")
    return {"state": state, "completedSteps": completed, "label": f"步骤 {completed + 1}/6 · {title}"}


class InstallApi:
    def __init__(self, source_app: Path, current_version: str):
        self.source_app = source_app
        self.current_version = current_version
        self.target_app = Path("/Applications") / f"{APP_NAME}.app"
        self.installing = False
        self._lock = threading.Lock()
        self._request_id = ""
        self._failure_codes = []
        # 2.8.1：失败时阶段会被改成 rolling_back，记下在哪一步失败、是哪类错误，排障信息里才看得出来。
        self._failed_stage = ""
        self._failure_kind = ""
        self._stage_started = time.monotonic()
        self._status = {"stage": "ready", "message": "无需拖动图标，点击下方即可安装或打开。", "errorCode": ""}

    def status(self):
        state = dict(self._status)
        elapsed = max(0, int(time.monotonic() - self._stage_started))
        state["stageElapsedSeconds"] = elapsed
        state["progress"] = _install_progress(state["stage"], state.get("errorCode", ""))
        if self.installing and not state.get("errorCode") and elapsed >= 10:
            state["message"] += f"（本阶段已等待 {elapsed} 秒，请勿重复安装）"
        return state

    def _stage(self, stage):
        previous = str(self._status.get("stage") or "")
        if stage == "rolling_back" and previous and previous != "rolling_back":
            self._failed_stage = previous
        self._stage_started = time.monotonic()
        messages = {
            "checking": "正在检查安装条件；旧版本暂不退出…",
            "recovering": "正在检查上次安装记录并恢复…",
            "rolling_back": "新版尚未通过检查，正在安全恢复原版本；请不要关闭窗口或重复安装…",
            "preparing": "正在准备新版；若系统请求安装权限，请在系统弹窗中确认…",
            "prepared": "新版文件已准备并校验完成。",
            "stopping": "正在关闭旧版及尚未完成的上传、下载…",
            "swapping": "正在替换应用程序，请不要关闭电脑…",
            "opening": "正在打开新版并检查窗口；如果 macOS 询问，请点击“打开”…",
            "healthy": "新版窗口与后台均已通过启动检查。",
            "complete": "安装和启动检查已完成，即将进入风聆Studio。",
        }
        self._status = {"stage": stage, "message": messages.get(stage, "正在安装…"), "errorCode": ""}

    def copy_diagnostics(self):
        import platform
        state = self.status()
        try:
            record = manual_upgrade._safe_json_file(manual_upgrade.installation_record_path(self.target_app))
        except Exception:
            record = {}
        nonce = str(record.get("nonce") or "")
        import re
        files = {"正式副本": self.target_app.exists()}
        if re.fullmatch(r"[0-9a-f]{12}", nonce):
            for label, kind in (("恢复备份", "backup"), ("准备副本", "install")):
                files[label] = (self.target_app.parent / f".{self.target_app.stem}.{kind}-{nonce}.app").exists()
        phase = record.get("phase")
        if not isinstance(phase, str) or phase not in {"preparing", "prepared", "swapping", "opening", "healthy", "restored", "recovery"}:
            phase = "无有效记录"
        report = "\n".join(["风聆Studio 安装排障信息", f"版本：{self.current_version}",
            f"芯片：{platform.machine()}", f"macOS：{platform.mac_ver()[0]}",
            f"阶段：{state['stage']}", f"错误代码：{state['errorCode'] or 'INSTALL_PENDING'}",
            f"失败步骤：{self._failed_stage or '无'}", f"错误类型：{self._failure_kind or '无'}",
            f"恢复记录阶段：{phase}",
            *[f"{label}：{'存在' if exists else '不存在'}" for label, exists in files.items()],
            f"运行位置：{'隔离目录' if '/AppTranslocation/' in str(self.source_app) else '安装包或普通目录'}",
            f"错误链：{' → '.join(self._failure_codes) or '无'}",
            f"请求编号：{self._request_id or 'NOT_STARTED'}", "请将这段信息发给风聆智能客服。"])
        proc = subprocess.run(["/usr/bin/pbcopy"], input=report, text=True, timeout=5, check=False)
        return {"ok": proc.returncode == 0}

    def _finish_installation(self):
        # 先让前端收到结果，再退出 DMG 中的当前进程。
        threading.Timer(1.2, lambda: os._exit(0)).start()

    def install(self):
        if not self._lock.acquire(blocking=False):
            return {"ok": False, "message": "安装正在进行，请稍候。"}
        self.installing = True
        self._failure_codes = []
        self._failed_stage = ""
        self._failure_kind = ""
        import uuid
        self._request_id = uuid.uuid4().hex[:12].upper()
        process_lock = None
        process_lock_entered = False
        try:
            self._stage("checking")
            process_lock = manual_upgrade.installation_lock(self.target_app, timeout=1.0)
            process_lock.__enter__()
            process_lock_entered = True
            source_family = manual_upgrade.bundle_family(self.source_app)
            if not source_family:
                raise manual_upgrade.UpgradeError("安装包身份不完整，请重新下载官方安装包。")
            # 在关闭任何旧进程前先验证安装源，顺序不能反。
            manual_upgrade.verify_official_app(self.source_app, self.current_version)
            self._stage("recovering")
            manual_upgrade.recover_installation(self.target_app)
            self._stage("checking")
            default_port = int(_build_default_port())
            verified_legacy_family = ""
            target_version = manual_upgrade.bundle_version(self.target_app) if self.target_app.exists() else ""
            target_family = ""
            switching_formal_install = False
            other_family_copies: list[manual_upgrade.AppCopy] = []
            if self.target_app.exists():
                target_family = manual_upgrade.bundle_family(self.target_app)
                if not manual_upgrade.installed_bundle_allowed(self.target_app) or not target_family:
                    raise manual_upgrade.UpgradeError(
                        "‘应用程序’中已有一个无法确认的同名软件。为保护现有文件，本次未覆盖。"
                    )
                # 关闭前先验证磁盘上的原安装确实是同一开发者签名的软件。
                try:
                    installed_integrity.verify_or_recover_installed_cache(
                        self.target_app, target_version,
                        verify=manual_upgrade.verify_existing_app,
                        copy=manual_upgrade._run_ditto,
                    )
                except installed_integrity.CacheRecoveryError as exc:
                    raise manual_upgrade.InstallFailure(
                        "INSTALL_EXISTING_MODIFIED",
                        "电脑里的原安装未通过完整性检查，本次未覆盖。请复制安装排障信息联系客服；不要删除卡密或历史数据。",
                    ) from exc
                switching_formal_install = target_family != source_family
                if switching_formal_install:
                    known_families = {
                        manual_upgrade.FAMILY_PRIMARY,
                        manual_upgrade.FAMILY_ALTERNATE,
                    }
                    if source_family not in known_families or target_family not in known_families:
                        raise manual_upgrade.UpgradeError(
                            "本机已有一份无法安全切换的正式安装，请联系客服处理。"
                        )
                    if target_version and manual_upgrade.compare_versions(
                        target_version, self.current_version
                    ) > 0:
                        raise manual_upgrade.UpgradeError(
                            "本次安装包版本较旧，请获取同版本或更新版本后再切换。"
                        )
            known_families = {
                manual_upgrade.FAMILY_PRIMARY,
                manual_upgrade.FAMILY_ALTERNATE,
            }
            other_family_copies = manual_upgrade.scan_alternate_family_copies(
                self.source_app, known_families
            )
            # Running DMG/isolated copies are process-only takeover candidates.
            # Keep them out of the later filesystem cleanup list.
            running_other_copies = [item for item in manual_upgrade.running_install_copies(
                self.source_app, self.current_version, allowed_families=known_families
            ) if manual_upgrade.bundle_family(item.path) != source_family]
            if any(
                manual_upgrade.compare_versions(item.version, self.current_version) > 0
                for item in other_family_copies
            ):
                raise manual_upgrade.UpgradeError(
                    "检测到更新的正式版本，请获取同版本或更新版本的安装包后再切换。"
                )
            if switching_formal_install or other_family_copies or running_other_copies:
                if not _confirm_formal_install_switch():
                    raise manual_upgrade.UpgradeError("已取消切换，原有软件保持不变。")

            def stop_old_after_preparation():
                self._stage("stopping")
                families_to_retire: dict[str, int] = {}
                if target_family:
                    families_to_retire[target_family] = _bundle_runtime_port(self.target_app, default_port)
                for item in [*other_family_copies, *running_other_copies]:
                    family = manual_upgrade.bundle_family(item.path)
                    if family and family != source_family:
                        families_to_retire.setdefault(family, _bundle_runtime_port(item.path, 23940))
                verified_legacy_family = ""
                for family, port in families_to_retire.items():
                    _retire_install_runtime_instances(family, port)
                if source_family not in families_to_retire and _retire_install_runtime_instances(source_family, default_port):
                    verified_legacy_family = source_family
                elif target_family == source_family:
                    verified_legacy_family = source_family
                if self.target_app.exists():
                    if not switching_formal_install:
                        _migrate_scoped_channel_data(target_family)
                    if not manual_upgrade.stop_processes_for_bundle(self.target_app, force=True):
                        raise manual_upgrade.UpgradeError("旧版本窗口仍在运行，无法安全完成替换。请稍后重试安装。")
                elif verified_legacy_family:
                    _migrate_scoped_channel_data(verified_legacy_family)
                _stop_verified_old_copy_processes(self.source_app, self.current_version)
                for item in [*other_family_copies, *running_other_copies]:
                    if manual_upgrade._same_path(item.path, self.target_app):
                        continue
                    if not manual_upgrade.stop_processes_for_bundle(item.path, force=True):
                        raise manual_upgrade.UpgradeError("原版本仍有窗口在运行，无法安全切换。请稍后重试安装。")
            result = manual_upgrade.install_app(
                self.source_app,
                self.target_app,
                replace_family=target_family if switching_formal_install else "",
                before_swap=stop_old_after_preparation,
                progress=self._stage,
                health_func=lambda target, version, family: manual_upgrade.installed_app_healthy(
                    target, version, family, port=_bundle_runtime_port(target, default_port)
                ),
            )
            cleanup = _cleanup_verified_old_copies(
                self.target_app, self.current_version, other_family_copies
            )
            result["oldCopiesMoved"] = int(cleanup.get("moved") or 0)
            result["oldCopiesSkipped"] = int(cleanup.get("skipped") or 0)
            message = "已打开应用程序里的更新版本。" if result.get("openedNewer") else "安装完成，正在打开新版。"
            if result["oldCopiesMoved"]:
                message += f" 已将 {result['oldCopiesMoved']} 个旧副本移入废纸篓。"
            if result["oldCopiesSkipped"]:
                message += " 个别旧副本未能清理，可稍后在软件内重新检查。"
            self._stage("complete")
            self._finish_installation()
            return {"ok": True, "message": message, **result, "progress": self.status()["progress"]}
        except manual_upgrade.UpgradeError as exc:
            self._failure_kind = _install_failure_kind(exc)
            cause = exc
            for _ in range(5):
                if cause is None:
                    break
                code = getattr(cause, "code", "")
                if isinstance(code, str) and code.startswith("INSTALL_") and code.replace("_", "").isalnum():
                    self._failure_codes.append(code)
                cause = cause.__cause__
            code, message = manual_upgrade.install_error_details(exc)
            self._status.update(errorCode=code, message=message)
            return {"ok": False, **self.status()}
        except Exception as exc:
            self._failure_kind = _install_failure_kind(exc)
            code, message = manual_upgrade.install_error_details(exc)
            self._status.update(errorCode=code, message=message)
            return {"ok": False, **self.status()}
        finally:
            if process_lock is not None and process_lock_entered:
                process_lock.__exit__(None, None, None)
            self.installing = False
            self._lock.release()


def _run_install_page(source_app: Path, current_version: str) -> int:
    try:
        import webview
    except ImportError:
        sys.stderr.write("缺少界面组件，无法显示安装页。\n")
        return 1
    api = InstallApi(source_app, current_version)
    window = webview.create_window(
        ui_identity.title("安装风聆Studio"),
        html=ui_identity.decorate_html(INSTALL_PAGE_HTML),
        width=760,
        height=620,
        min_size=(640, 520),
        js_api=api,
    )
    try:
        window.events.closing += lambda: not api.installing
    except Exception:
        pass
    webview.start(private_mode=True, icon=_native_icon_path())
    return 0


# ─────────────────────────── 内置登录：token 捕获 ───────────────────────────
def _read_cookie_session(window) -> str:
    """从 WKWebView cookie 仓抓 __session（HttpOnly，document.cookie 读不到，这里能读）。"""
    try:
        cookies = window.get_cookies() or []
    except Exception:
        return ""
    candidates = []
    for c in cookies:
        try:
            for name in c:  # SimpleCookie 可迭代出 morsel 名
                if name == "__session" or name.startswith("__session"):
                    domain = str(c[name]["domain"] or "").lstrip(".").lower()
                    if domain and domain != "suno.com" and not domain.endswith(".suno.com"):
                        continue
                    val = c[name].value
                    if val:
                        candidates.append(val)
        except Exception:
            continue
    return suno_session.select(candidates)


def _jwt_exp_seconds(token: str) -> int:
    """读取 JWT 的 exp；非 JWT/无 exp 返回 0，交给兼容路径处理。"""
    try:
        payload = str(token).split(".")[1]
        payload += "=" * ((4 - len(payload) % 4) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload).decode("utf-8", errors="replace"))
        return int(claims.get("exp") or 0)
    except Exception:
        return 0


def _token_is_fresh(token: str, min_ttl_sec: int = 30) -> bool:
    """与接收端使用同一有效期门槛，不接受 opaque Cookie。"""
    exp = _jwt_exp_seconds(token)
    return bool(exp and exp > int(time.time()) + max(0, int(min_ttl_sec)))


def _capture_token(window, deadline: float, *, cancelled=None):
    """在 window 里轮询抓 token，返回 (token, source, device_id) 或 (None, None, "")。"""
    is_cancelled = cancelled or (lambda: False)
    while time.time() < deadline and not _native_closing.is_set() and not is_cancelled():
        request_seq = 0
        try:
            request_seq = int(window.evaluate_js(KICK_JS) or 0)
        except Exception:
            request_seq = 0
        tok = ""
        attempt_deadline = min(deadline, time.time() + 6.0)
        while request_seq and time.time() < attempt_deadline:
            if _native_closing.wait(0.35) or is_cancelled():
                return None, None, ""
            try:
                raw = window.evaluate_js(
                    "JSON.stringify({seq:Number(window.__probeSeq)||0,"
                    "state:String(window.__probeState||''),token:window.__probeTok||''})"
                ) or "{}"
                probe = json.loads(str(raw))
            except Exception:
                probe = {}
            if int(probe.get("seq") or 0) != request_seq:
                continue
            state = str(probe.get("state") or "")
            if state == "done":
                tok = str(probe.get("token") or "")
                break
            if state in {"error", "no-clerk"}:
                break
        if _native_closing.is_set() or is_cancelled():
            return None, None, ""
        ck = _read_cookie_session(window)
        selected = suno_session.select([tok, ck])
        if selected:
            source = "in-app-webview-clerk" if selected == tok else "in-app-webview-cookie"
            return selected, source, _read_device_id(window)
        _native_closing.wait(0.5)
    return None, None, ""


def _read_device_id(window) -> str:
    """对齐 Win 3.1：Device-Id 值来自 suno 页面 localStorage.ajs_anonymous_id。"""
    try:
        v = window.evaluate_js("localStorage.getItem('ajs_anonymous_id') || ''")
        return str(v or "")
    except Exception:
        return ""


def _post_token(
    token: str,
    source: str,
    device_id: str = "",
    *,
    explicit: bool = False,
    operation_id: str = "",
) -> bool:
    """以 App 私有密钥把登录态交给当前本机引擎。"""
    body = json.dumps({
        "token": token,
        "tokenSource": source,
        "deviceId": device_id,
        "explicit": bool(explicit),
        "operationId": operation_id,
        "ts": int(time.time() * 1000),
    }).encode("utf-8")
    internal_secret = login_security.load_or_create_secret(IN_APP_SECRET_FILE)
    req = urllib.request.Request(
        BASE_URL + "/suno-token", data=body, method="POST",
        headers={
            "Content-Type": "application/json",
            "Origin": "https://suno.com",
            "X-Fengling-In-App-Secret": internal_secret,
        },
    )
    try:
        # 这是 App 与自己本机后台之间的私有通信，绝不能继承系统/VPN 代理。
        # 否则代理会把 127.0.0.1 请求误送到外网，表现为与 Suno 无关的 50x。
        with manual_upgrade.loopback_open(req, timeout=5) as r:
            return r.status == 200
    except Exception:
        return False


_login_window = None
_login_window_reload_required = None
_owned_engine_server = None
_native_close_instance = ""
_main_window = None
_native_activation = threading.Event()
_native_window_ready = threading.Event()
_native_closing = threading.Event()
_native_recovery_lock = threading.Lock()
_native_cleanup_thread = None
_restart_requested = False
_login_lock = threading.Lock()      # 保护登录窗的创建/显示
_capture_lock = threading.Lock()    # 保证任一时刻只有一个 _capture_token 在跑（用户点登录 vs 后台刷新）
_login_refresh_enabled = threading.Event()
_login_operation_lock = threading.RLock()
_login_operation_generation = 0


def _cancel_login_operations() -> int:
    global _login_operation_generation
    with _login_operation_lock:
        _login_operation_generation += 1
        _login_refresh_enabled.clear()
        return _login_operation_generation


def _login_operation_current(generation: int) -> bool:
    with _login_operation_lock:
        return generation == _login_operation_generation and not _native_closing.is_set()


def _begin_login_operation(*, explicit: bool) -> tuple[int, str]:
    global _login_operation_generation
    with _login_operation_lock:
        if _native_closing.is_set():
            return -1, ""
        if explicit:
            _login_operation_generation += 1
            _login_refresh_enabled.clear()
        generation = _login_operation_generation
    # Never hold the local operation lock across HTTP; the backend cancellation
    # callback acquires it while holding the backend login-state lock.
    result = _native_backend_request("login-begin", {
        "intent": "explicit" if explicit else "refresh", "generation": str(generation)})
    operation = str(result.get("operationId") or "") if result.get("ok") else ""
    return generation, operation if _login_operation_current(generation) else ""


def _finish_login_operation(generation: int, operation: str) -> bool:
    if not operation or not _login_operation_current(generation):
        return False
    result = _native_backend_request("login-check", {"operationId": operation})
    with _login_operation_lock:
        if not result.get("ok") or not _login_operation_current(generation):
            return False
        _login_refresh_enabled.set()
        return True


def _on_login_closed(window=None, *args):
    """仅真实销毁登录窗才撤销捕获；hide/取消 closing 不触发此事件。"""
    global _login_window, _login_window_reload_required
    with _login_lock:
        # pywebview 的 closed 回调异步派发，旧窗口迟到的事件不能清掉新窗口。
        if window is not None and window is not _login_window:
            return
        _cancel_login_operations()
        _login_window = None
        _login_window_reload_required = None


def _ensure_login_window(show: bool = True):
    """取得或创建持久化 Suno 登录窗；已有 cookie 时可直接用于静默刷新。"""
    global _login_window, _login_window_reload_required
    import webview
    with _login_lock:
        if _native_closing.is_set():
            raise RuntimeError("软件正在退出")
        win = _login_window
        if win is None:
            # 登录窗必须在 webview.start 之前随主窗口一起创建。运行中再从
            # HTTP 工作线程创建窗口，在 macOS WKWebView 上会卡住 Clerk token
            # 读取，造成上传开头反复等待刷新超时。
            login_w, login_h, _ = compat.fit_window_size(1120, 820)
            login_x, login_y = compat.center_in_work_area(login_w, login_h)
            win = webview.create_window(
                ui_identity.title("登录 Suno"),
                "https://suno.com/",
                width=login_w,
                height=login_h,
                x=login_x,
                y=login_y,
                hidden=not show,
            )
            _login_window = win
            _login_window_reload_required = None
            try:
                win.events.closed += _on_login_closed
            except Exception:
                pass
        elif show:
            if _login_window_reload_required is win:
                # 断开账号会保留原生窗口但将网页清为空白；显式重连时才重新
                # 载入 Suno。不能销毁重建，也不能在普通 show 时打断登录表单。
                win.load_url("https://suno.com/")
                _login_window_reload_required = None
            try:
                win.show()
            except Exception:
                pass
    return win


def _stored_auth_allows_in_app_refresh() -> bool:
    if TOKEN_CAPTURE_BLOCK_FILE.exists():
        return False
    try:
        state = json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
    except Exception:
        return False
    return bool(
        isinstance(state, dict)
        and int(state.get("authSchema") or 0) >= 3
        and state.get("authKind") == "in-app"
        and state.get("accountSubject")
    )


def _refresh_active_token(timeout_sec: float = 20, *, explicit: bool = False) -> dict:
    """立即从保活的 Suno 登录窗重抓 Clerk token；供定时器和后端401共同调用。"""
    if not explicit and not (
        _login_refresh_enabled.is_set() and _stored_auth_allows_in_app_refresh()
    ):
        return {"ok": False, "message": "当前登录方式不允许内置窗口自动刷新"}
    generation, operation = _begin_login_operation(explicit=explicit)
    if not operation:
        return {"ok": False, "cancelled": True, "message": "这次登录已取消，请重新发起连接。"}
    created = _login_window is None
    try:
        win = _ensure_login_window(show=created)
    except Exception as exc:
        return {"ok": False, "message": f"无法打开 Suno 登录窗：{exc}"}
    if created:
        time.sleep(4)
    acquired = _capture_lock.acquire(timeout=max(1.0, min(5.0, float(timeout_sec))))
    if not acquired:
        return {"ok": False, "message": "登录状态正在刷新，请稍后重试"}
    try:
        tok, src, dev = _capture_token(win, time.time() + max(3.0, float(timeout_sec)),
                                       cancelled=lambda: not _login_operation_current(generation))
        if (tok and _login_operation_current(generation)
                and _post_token(tok, src, dev, explicit=explicit, operation_id=operation)
                and _finish_login_operation(generation, operation)):
            try:
                win.hide()
            except Exception:
                pass
            return {"ok": True, "source": src, "message": "登录状态已刷新"}
        if not _login_operation_current(generation):
            return {"ok": False, "cancelled": True, "message": "这次登录已取消，请重新发起连接。"}
        if created:
            try:
                win.show()
            except Exception:
                pass
        return {"ok": False, "message": "未能自动恢复登录，登录窗已保留供重新登录"}
    finally:
        _capture_lock.release()


# 继承旧版卡密后台最坏要：等授权文件锁约 30 秒 + 机器码探针最多 40 秒 + 一次联网验证
# （含重试约半分钟）。界面这头要等得比它久，否则后台其实存好了，界面却报“连不上后台”。
_LEGACY_LICENSE_IMPORT_TIMEOUT = 150


def _native_backend_request(action: str, payload: Optional[dict] = None, *, timeout: float = 3) -> dict:
    """Native-only actions always address the backend serving this window."""
    try:
        secret = login_security.load_or_create_secret(IN_APP_SECRET_FILE)
        request = urllib.request.Request(
            BASE_URL + "/api/native/" + action,
            data=json.dumps(payload or {}).encode("utf-8"), method="POST",
            headers={"Content-Type": "application/json", "X-Fengling-In-App-Secret": secret},
        )
        # Loopback IPC must not be sent through a configured internet proxy.
        try:
            response = manual_upgrade.loopback_open(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            data = json.loads(response.read().decode("utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {"ok": False, "errorCode": "BACKEND_UNAVAILABLE",
            "message": "暂时无法连接软件后台，请稍后重试。"}


def _reserve_stem_save(web_app):
    """Windows：试听刚断开、伴奏正在合成这类短暂占用，最多等约 5 秒再报 BUSY。

    Mac 只尝试一次，行为不变。只等 BUSY；退出中、更新中照旧立即返回。
    """
    from stem_jobs import JobError
    deadline = time.monotonic() + 5.0
    while True:
        try:
            return web_app.reserve_stem_activity(_owned_engine_server, exclusive=True)
        except JobError as error:
            if not compat.IS_WINDOWS or error.code != "BUSY" or time.monotonic() >= deadline:
                raise
        time.sleep(0.2)


def _focus_windows_suno(family):
    """Raise a unique, already visible Suno tab. Never navigate or click it."""
    if not compat.IS_WINDOWS or family not in {"edge", "chrome"}:
        return False
    import ctypes
    from ctypes import wintypes

    user = ctypes.WinDLL("user32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    expected = "msedge.exe" if family == "edge" else "chrome.exe"
    candidates = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def visit(handle, _):
        hwnd = wintypes.HWND(handle)
        if not user.IsWindowVisible(hwnd):
            return True
        title = ctypes.create_unicode_buffer(512)
        user.GetWindowTextW(hwnd, title, len(title))
        if "suno" not in title.value.lower():
            return True
        pid = wintypes.DWORD()
        user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        process = kernel.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if not process:
            return True
        try:
            buf = ctypes.create_unicode_buffer(32768)
            size = wintypes.DWORD(len(buf))
            if (kernel.QueryFullProcessImageNameW(wintypes.HANDLE(process), 0, buf, ctypes.byref(size))
                    and os.path.basename(buf.value).lower() == expected):
                candidates.append(hwnd)
        finally:
            kernel.CloseHandle(wintypes.HANDLE(process))
        return True

    if not user.EnumWindows(visit, 0) or len(candidates) != 1:
        return False
    hwnd = candidates[0]
    if user.IsIconic(hwnd):
        user.ShowWindowAsync(hwnd, 9)  # SW_RESTORE
    return bool(user.SetForegroundWindow(hwnd))


class JsApi:
    """暴露给前端 window.pywebview.api 的桥。"""

    if compat.IS_WINDOWS:
        def focus_suno_window(self):
            import web_app
            return _focus_windows_suno(web_app.connected_browser_family())

    def save_stem_result(self, kind, format):
        """Only a native folder chooser may provide the destination path."""
        import webview
        from stem_separation import StemError
        from stem_jobs import JobError
        import stem_workspace
        import web_app
        workspace = getattr(_owned_engine_server, "stem_workspace", None)
        jobs = getattr(_owned_engine_server, "stem_jobs", None)
        if jobs is not None:
            workspace = jobs.workspace if jobs.snapshot()["state"] == "ready" else None
        if workspace is None or not webview.windows:
            return {"ok": False, "message": "没有可保存的伴奏结果，请先打开本地试用窗口。"}
        if not isinstance(kind, str) or not isinstance(format, str) or not workspace.can_save(kind, format):
            return {"ok": False, "message": "请选择有效的音轨和格式。"}
        # Shared lock across bridge objects prevents duplicate dialogs/copies.
        lock = getattr(_owned_engine_server, "stem_save_lock", None)
        if lock is None or not lock.acquire(blocking=False):
            return {"ok": False, "message": "正在保存，请不要重复点击。"}
        release = None
        try:
            stem_workspace.trace_export("reserve")
            release = _reserve_stem_save(web_app)
            if web_app.current_stem_workspace(_owned_engine_server) is not workspace:
                return {"ok": False, "message": "歌曲或账号已变化，请回到原任务再保存。"}
            chosen = webview.windows[0].create_file_dialog(webview.FileDialog.FOLDER)
            if not chosen:
                return {"ok": True, "cancelled": True, "message": "已取消保存，分离结果仍在，不会再次扣除积分。"}
            if web_app.current_stem_workspace(_owned_engine_server) is not workspace:
                return {"ok": False, "message": "Suno 账号或任务状态已变化，请回到原账号再保存。"}
            return workspace.save(kind, format, chosen[0])
        except (StemError, JobError) as error:
            stem_workspace.log_export_failure("bridge", error)
            return {"ok": False, "errorCode": error.code, "message": str(error) + " 已有结果仍保留，不要重新分离。"}
        except Exception as error:
            stem_workspace.log_export_failure("bridge", error)
            return {"ok": False, "message": "保存未能完成，请检查文件夹权限与可用空间后重试；不会改存到其他位置。"}
        finally:
            if release:
                release()
            lock.release()

    def restart_local_backend(self):
        """Explicit local recovery; never clear account data or stop a foreign owner."""
        global _restart_requested
        if _restart_requested:
            return {"ok": True, "message": "正在重新打开软件，请稍候，不必重复点击。"}
        if not _native_recovery_lock.acquire(blocking=False):
            return {"ok": False, "message": "正在恢复，请稍候，不必重复点击。"}
        try:
            if compat.IS_WINDOWS:
                if _windows_installed_root() is None:
                    return {"ok": False, "message": "请退出此窗口，从开始菜单或桌面图标重新打开风聆Studio。"}
                if not _main_window_closing():
                    return {"ok": False, "message": "后台仍有任务或正在更新，请等待完成后再恢复。"}
                _restart_requested = True
                if _main_window is not None:
                    _close_after_native_reply(_main_window)
                return {"ok": True, "message": "正在重新打开软件，卡密、登录和历史会保留。"}
            current_app = _current_app_bundle()
            if not current_app or manual_upgrade.is_install_only_path(current_app):
                return {"ok": False, "message": "请退出此窗口，从“应用程序”重新打开风聆Studio。"}
            # Only relaunch the exact official bundle running this native shell.
            manual_upgrade.verify_official_app(current_app, _current_version(current_app))
            if not _main_window_closing():
                return {"ok": False, "message": "后台仍有任务或正在更新，请等待完成后再恢复。"}
            _restart_requested = True
            if _main_window is not None:
                _close_after_native_reply(_main_window)
            return {"ok": True, "message": "正在重新打开软件，卡密、登录和历史会保留。"}
        except Exception:
            _restart_requested = False
            place = "开始菜单或桌面图标" if compat.IS_WINDOWS else "“应用程序”"
            return {"ok": False, "message": f"自动恢复没有完成，请退出后从{place}重新打开风聆Studio。"}
        finally:
            _native_recovery_lock.release()

    def exit_disconnected_window(self):
        if _main_window_closing() and _main_window is not None:
            _close_after_native_reply(_main_window)
            return {"ok": True}
        return {"ok": False, "message": "后台任务尚未完成，请先等待或停止任务。"}

    def find_legacy_windows_license(self):
        """只查本机旧版默认位置有没有卡密记录；不读出卡密、不联网。"""
        if not compat.IS_WINDOWS:
            return {"ok": True, "found": False}
        return _native_backend_request("legacy-license-discover")

    def import_legacy_windows_data(self, kind):
        if not compat.IS_WINDOWS or kind not in ("history", "license", "license-manual"):
            return {"ok": False, "message": "无法识别要导入的旧版数据。"}
        if kind == "license":
            # 先自动找旧版默认位置；一个都没找到时直接请客户手动选文件夹。
            # 找到了但用不了（offerManual），先把原因告诉客户，按钮换成“手动选择”，
            # 下一次点击（license-manual）直接弹文件夹选择。
            automatic = _native_backend_request("legacy-license-auto", timeout=_LEGACY_LICENSE_IMPORT_TIMEOUT)
            if automatic.get("ok") or not automatic.get("notFound"):
                return automatic
        kind = "license" if kind == "license-manual" else kind
        import webview
        try:
            if not webview.windows:
                return {"ok": False, "message": "请在风聆Studio 主窗口选择旧版数据文件夹。"}
            chosen = webview.windows[0].create_file_dialog(webview.FileDialog.FOLDER)
            if not chosen:
                return {"ok": True, "cancelled": True}
        except Exception:
            return {"ok": False, "message": "未能打开文件夹选择窗口，请稍后重试。"}
        return _native_backend_request(
            f"legacy-{kind}-import", {"directory": str(chosen[0])},
            timeout=_LEGACY_LICENSE_IMPORT_TIMEOUT if kind == "license" else 60,
        )

    def choose_download_folder(self):
        """目标目录只能经主窗口原生选择，不接受网页提供的磁盘路径。"""
        import webview
        state = _native_backend_request("download-status")
        if not state.get("ok"):
            return state
        if state.get("running"):
            return {"ok": False, "message": "请先完成或取消下载，再更换保存位置。"}
        try:
            windows = webview.windows
            if not windows:
                return {"ok": False, "message": "请在风聆Studio 主窗口选择保存位置。"}
            chosen = windows[0].create_file_dialog(webview.FileDialog.FOLDER)
            if not chosen:
                return {"ok": True, "cancelled": True}
            return _native_backend_request("download-directory", {"directory": str(chosen[0])})
        except Exception:
            return {"ok": False, "message": "没有选定保存文件夹，请稍后重试。"}

    def open_suno_login(self):
        """打开内置 Suno 登录窗，抓到 token 回传引擎；登录后隐藏保活。"""
        cancelled = {"ok": False, "cancelled": True, "message": "这次登录已取消，已停止等待登录。请按当前需要重新连接。"}
        try:
            if _native_closing.is_set():
                return cancelled
            generation, operation = _begin_login_operation(explicit=True)
            if not operation:
                return cancelled
            win = _ensure_login_window(show=True)
            if _native_closing.wait(4) or not _login_operation_current(generation):
                return cancelled
            while not _capture_lock.acquire(timeout=0.25):
                if not _login_operation_current(generation):
                    return cancelled
            try:
                tok, src, dev = _capture_token(win, time.time() + 300,
                    cancelled=lambda: not _login_operation_current(generation))
            finally:
                _capture_lock.release()
            if not _login_operation_current(generation):
                return cancelled
            if (tok and _post_token(tok, src, dev, explicit=True, operation_id=operation)
                    and _finish_login_operation(generation, operation)):
                try:
                    win.hide()  # 登录后隐藏，保活以便后台刷新
                except Exception:
                    pass
                return {"ok": True, "source": src, "message": "已连接"}
            return {"ok": False, "message": "尚未完成登录，请在登录窗口完成后再点一次“连接 Suno 账号”"}
        except Exception as exc:
            return {"ok": False, "message": "登录失败：%s" % exc}

    _browser_login_lock = threading.Lock()
    _browser_login_opened = None
    _browser_login_opened_at = 0.0
    # “已安装，继续连接”对同一张票只立即补开一次；之后同普通重复点击。
    _browser_login_reopened_ticket = ""
    # 普通重复点击至少隔这么久才补开新页面：国内网络下 suno.com 首屏常超过 8 秒，
    # 太短会在第一页还没加载完、助手还没报到时又开一页。
    _BROWSER_LOGIN_REOPEN_AFTER_SECONDS = 20.0

    def _create_browser_pairing(self, restart=False):
        """为自动登录准备一次性内部凭据；不向客户展示或提供手工输入。"""
        try:
            _cancel_login_operations()
            secret = login_security.load_or_create_secret(IN_APP_SECRET_FILE)
            req = urllib.request.Request(
                BASE_URL + "/api/login/pair/start",
                data=b'{"restart":true}' if restart else b"{}",
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "X-Fengling-In-App-Secret": secret,
                },
            )
            # 一次性配对凭据由 App 自己的本机后台生成。显式禁用代理，
            # 避免 VPN/系统代理将 127.0.0.1 误判为外网请求并返回 50x。
            with manual_upgrade.loopback_open(req, timeout=5) as response:
                data = json.loads(response.read().decode("utf-8", errors="replace") or "{}")
            return data if isinstance(data, dict) else {"ok": False, "message": "无法准备安全连接"}
        except urllib.error.HTTPError as exc:
            if int(exc.code) == 409:
                try:
                    data = json.loads(exc.read().decode("utf-8", errors="replace") or "{}")
                    if isinstance(data, dict) and data.get("reason") == "pairing-locked":
                        return data
                except Exception:
                    pass
            return {
                "ok": False,
                "reason": "loopback-http-error",
                "message": f"无法准备安全连接：本机后台返回 HTTP {int(exc.code)}。请重启风聆Studio 后重试。",
            }
        except urllib.error.URLError as exc:
            reason = str(getattr(exc, "reason", "") or "").strip()
            suffix = f"（{reason}）" if reason else ""
            return {
                "ok": False,
                "reason": "loopback-unreachable",
                "message": f"无法准备安全连接：风聆Studio 本机后台暂时未响应{suffix}。请重启软件后重试。",
            }
        except Exception as exc:
            return {"ok": False, "message": f"无法准备安全连接：{exc}"}

    def open_browser_login(self, restart=False, reopen=False):
        # pywebview 桥可能并发调用；锁覆盖创建票据到打开浏览器，且不排队生成新票。
        if not isinstance(restart, bool) or not isinstance(reopen, bool):
            return {"ok": False, "message": "重新连接参数无效。"}
        if not JsApi._browser_login_lock.acquire(blocking=False):
            return {"ok": False, "reason": "pairing-in-progress", "message": "正在准备浏览器连接，请稍候，不必重复点击。"}
        try:
            return self._open_browser_login(restart, reopen)
        finally:
            JsApi._browser_login_lock.release()

    def _open_browser_login(self, restart=False, reopen=False):
        """在可用的 Chrome / Edge 中打开 Suno，由登录助手自动完成配对。

        配对凭据只放在 URL fragment 里，不会发给 Suno 服务器；
        扩展读取后会立即从地址栏清掉，并在 5 分钟内等待用户完成登录。
        """
        try:
            import web_app as engine_web_app
            browser_status = engine_web_app.google_login_browser_status()
            if not browser_status.get("supported"):
                return {
                    "ok": False,
                    "reason": "unsupported-browser",
                    "message": engine_web_app.UNSUPPORTED_GOOGLE_LOGIN_MESSAGE,
                    "defaultBrowser": browser_status.get("name") or "",
                }
            browser_family = str(browser_status.get("family") or "")
            helper_status = engine_web_app.browser_helper_status(
                browser_family=browser_family
            )
            # [1.9.3] 迁移提示【不再阻断登录】，只作为 UX 提醒。
            #
            # 安全依据不放在助手自报的公开扩展 ID 上。端点会用它识别旧版并给出
            # 迁移提示，但真正的身份边界是一次性配对票据、每个浏览器 Profile 的
            # 随机 clientSecret、账号绑定与 browserClientKey。
            #
            # 之所以不在登录前拦：判定依赖内容脚本定时心跳，而 Chrome 对后台/冻结页
            # 的链式 setInterval 会按分钟批处理甚至完全不跑，"没收到心跳"既不能证明
            # 旧助手已删（客户删了却被继续拦，快照要等一个完整 TTL 才过期），也不能
            # 证明它还在（后台节流时反而会被误判为干净）。用它当硬闸门两头都不成立。
            migration_hint = ""
            if engine_web_app.browser_helper_install_mode() == "store" and (
                helper_status.get("migrationRequired")
                or helper_status.get("duplicateDetected")
            ):
                migration_hint = (
                    "检测到旧的手动安装版登录助手。请先点“安装 Google 登录助手（Chrome 商店）”装商店版，"
                    "再点“打开扩展管理页，删除旧助手”，只保留商店版。"
                )
            pairing = self._create_browser_pairing(restart=True) if restart else self._create_browser_pairing()
            if not isinstance(pairing, dict) or not pairing.get("ok") or not pairing.get("ticket"):
                return pairing if isinstance(pairing, dict) else {"ok": False, "message": "无法准备浏览器连接"}
            ticket = str(pairing["ticket"]).strip().upper()
            fragment = urllib.parse.urlencode({"fengling-connect": ticket})
            opened_key = (BASE_URL, browser_family, ticket)
            already_opened = bool(pairing.get("reused") and JsApi._browser_login_opened == opened_key)
            # 同一张票已打开过、但助手始终没有带着这张票报到：原页面多半是在装助手之前
            # 打开的（MV3 不会给已打开的页面补注入脚本），或已被 Suno 跳转丢了票据。
            # 这时让客户“回到刚才的页面”只会空等到超时，改为用同一张票再开一个新页面。
            # 助手已在本次连接中报到（客户正在登录）时仍不重复开页。
            # 2.8.1：等待中的助手每几秒带票报到一次；20 秒没再报到，多半是连接页被关掉了，
            # 这时也允许用同一张票补开（新页面会接过票据，不延长有效期）。
            helper_on_ticket = bool(helper_status.get("currentPairing")) and float(
                helper_status.get("ageSeconds") or 0) < 20
            if already_opened and not helper_on_ticket:
                waited = time.monotonic() - JsApi._browser_login_opened_at
                first_reopen = reopen and JsApi._browser_login_reopened_ticket != ticket
                if first_reopen or waited >= JsApi._BROWSER_LOGIN_REOPEN_AFTER_SECONDS:
                    already_opened = False
                    if reopen:
                        JsApi._browser_login_reopened_ticket = ticket
            if not already_opened and not engine_web_app.open_url(
                "https://suno.com/#" + fragment,
                preferred_browser_family=str(browser_status.get("family") or ""),
                allow_default_fallback=False,
                helper_profile=True,
            ):
                return {
                    "ok": False,
                    "reason": "browser-open-failed",
                    "message": "没有成功打开 Chrome 或 Edge，请检查浏览器后重试。",
                }
            JsApi._browser_login_opened = opened_key
            if not (pairing.get("reused") and already_opened):
                JsApi._browser_login_opened_at = time.monotonic()
            if migration_hint:
                # 提示已经交给界面。这里只清理陈旧的手动助手显示快照；真正的配对
                # 鉴权不依赖该快照，旧助手若仍运行会在下次报到时再次被识别。
                engine_web_app.dismiss_browser_helper_migration_hint(browser_family)
            return {
                "ok": True,
                "message": (
                    (migration_hint + "\n\n") if migration_hint else ""
                ) + ("本次连接仍有效，请回到刚才的 Suno 页面继续登录；未重复打开页面。" if already_opened else "已打开 Suno，登录后会自动连接。"),
                "migrationHint": migration_hint,
                "defaultBrowser": str(browser_status.get("name") or ""),
                "expiresIn": int(pairing.get("expiresInSeconds", pairing.get("expiresIn", 300))),
                "expiresAt": pairing.get("expiresAt"),
                "reused": bool(pairing.get("reused")),
                "browserOpened": not already_opened,
            }
        except Exception as exc:
            return {"ok": False, "message": f"无法打开浏览器登录：{exc}"}


def _token_refresher():
    """只为仍启用的内置登录保活；按 exp 判断，不假设令牌固定一小时。"""
    while not _native_closing.wait(30):
        if not (
            _login_refresh_enabled.is_set() and _stored_auth_allows_in_app_refresh()
        ):
            continue
        win = _login_window
        if win is None:
            continue
        try:
            stored = json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
            if _token_is_fresh(str(stored.get("token") or ""), min_ttl_sec=90):
                continue
            _refresh_active_token(timeout_sec=20)
        except Exception:
            pass


def _refresh_token_after_gui_start():
    """GUI 与隐藏登录窗就绪后立刻刷新一次，上传时直接使用新 token。"""
    with _login_operation_lock:
        generation = _login_operation_generation
    time.sleep(5)
    with _login_operation_lock:
        if not _login_operation_current(generation) or not _stored_auth_allows_in_app_refresh():
            return
        _login_refresh_enabled.set()
    try:
        _refresh_active_token(timeout_sec=25)
    except Exception:
        pass


def _disconnect_login_state() -> dict:
    """停止静默刷新，并清掉内置 WKWebView 的 Suno Cookie 与网页存储。"""
    global _login_window_reload_required
    _cancel_login_operations()
    win = _login_window
    errors: list[str] = []
    if win is not None:
        try:
            win.evaluate_js(
                "try{localStorage.clear();sessionStorage.clear();}catch(e){};true"
            )
        except Exception as exc:
            errors.append("网页存储未清除")
            sys.stderr.write(f"disconnect login web storage failed: {exc}\n")
        try:
            win.clear_cookies()
            # Cocoa 后端使用 WKWebsiteDataStore.defaultDataStore()，clear_cookies
            # 是异步的。必须读取真实 Cookie 直到为空，不能“调用没报错”就向
            # 客户宣称清除成功，否则立即换账号时仍可能复活旧 Suno 会话。
            deadline = time.monotonic() + 8.0
            while True:
                cookies = win.get_cookies() or []
                if not cookies:
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeError("WKWebView cookies still present")
                time.sleep(0.1)
        except Exception as exc:
            errors.append("Cookie 未清除")
            sys.stderr.write(f"disconnect login cookies failed: {exc}\n")
        try:
            _login_window_reload_required = win
            win.load_url("about:blank")
            win.hide()
        except Exception as exc:
            errors.append("登录窗口未重置")
            sys.stderr.write(f"disconnect login window reset failed: {exc}\n")

    # WEBVIEW_STORAGE 是 pywebview 的作用域工作目录；当前 Cocoa 后端的真实
    # Cookie 位于系统 WKWebsiteDataStore，上面已经通过 clear_cookies + 回读
    # 负责清除。这里继续重置私有工作目录，作为其它平台/后续后端的补充防线。
    storage_reset = False
    try:
        storage = Path(WEBVIEW_STORAGE)
        # WEBVIEW_STORAGE 按授权服务 hash 放在共享 BASE_DATA_ROOT 下；次级
        # 分发系列的业务 DATA_ROOT 位于 editions/，不能拿它做父目录判断。
        data_root = Path(BASE_DATA_ROOT).resolve(strict=False)
        resolved = storage.resolve(strict=False)
        if resolved == data_root or data_root not in resolved.parents or storage.is_symlink():
            raise RuntimeError("unsafe scoped login storage")
        if storage.exists():
            shutil.rmtree(storage)
        if storage.exists():
            raise RuntimeError("scoped login storage still exists")
        # pywebview 在启动时持有 storage_path。删除旧账号数据后
        # 立即重建一个空的私有目录，供同一会话重新登录写入。
        storage.mkdir(parents=True, mode=0o700, exist_ok=True)
        try:
            storage.chmod(0o700)
        except OSError:
            pass
        storage_reset = True
    except Exception as exc:
        errors.append("本机登录缓存未完全清除")
        sys.stderr.write(f"disconnect persistent login storage failed: {exc}\n")
    return {
        "ok": not errors,
        "storageCleared": storage_reset,
        "message": (
            "内置登录状态已清除"
            if not errors
            else "Suno 连接已断开，但本机登录缓存没有完全清除。请彻底退出风聆Studio后重新打开，再点一次“断开 Suno 连接”。"
        ),
    }


def _close_after_native_reply(window) -> None:
    """Let the JS bridge finish its reply before destroying its WKWebView.

    Closing synchronously inside JsApi leaves pywebview's non-daemon reply
    thread waiting for JavaScript in an already destroyed window, so the old
    native process never exits. Waiting for that exact thread is deterministic,
    unlike a short fixed delay on a slower customer machine.
    """
    caller = threading.current_thread()
    def close_after_reply():
        caller.join(timeout=8)
        if caller.is_alive():
            # Don't destroy a WebView whose bridge is still delivering a reply.
            # The user can still close via the native titlebar; no foreign PID
            # or account state is touched.
            return
        window.destroy()
    threading.Thread(target=close_after_reply, daemon=True).start()


def _request_main_window_activation() -> bool:
    if _native_closing.is_set():
        return False
    _native_activation.set()  # coalesce clicks while the first window loads
    return _native_window_ready.is_set()


def _native_activation_worker() -> None:
    while not _native_closing.is_set():
        if not _native_activation.wait(.25):
            continue
        if not _native_window_ready.wait(.25):
            continue
        _native_activation.clear()
        window = _main_window
        if window is not None and not _native_closing.is_set():
            try:
                window.restore()
                window.show()
            except Exception:
                pass
        _native_closing.wait(.4)


def _activate_verified_existing(current_version: str, current_app: Optional[Path], timeout: float = 8.0) -> bool:
    """Reuse an official native owner; never attach another shell to its server."""
    expected_family = manual_upgrade.bundle_family(current_app) if current_app else ""
    deadline = time.monotonic() + max(.1, min(12.0, timeout))
    while time.monotonic() < deadline:
        identity = _runtime_identity_info()
        version = str(identity.get("appVersion") or "")
        decision = manual_upgrade.decide_port_owner(identity, current_version)
        pid = manual_upgrade.validated_listener_pid(PORT, identity, expected_family=expected_family)
        if not pid or decision.action not in {"same", "newer"}:
            return False
        if decision.action == "same" and not _same_runtime_build(identity):
            return False
        result = _native_backend_request("activate-window", {"instanceId": str(identity.get("instanceId") or "")})
        if result.get("ok"):
            return True
        # Old official builds have no activation IPC. Activate only their
        # kernel-validated PID, not an ambiguous bundle name or any other app.
        if version and manual_upgrade.compare_versions(version, "2.2.0") < 0 and identity.get("nativeUiReady"):
            try:
                from AppKit import NSRunningApplication, NSApplicationActivateIgnoringOtherApps
                running = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
                return bool(running and running.activateWithOptions_(NSApplicationActivateIgnoringOtherApps))
            except Exception:
                return False
        time.sleep(.25)
    return False


def _native_close_reservation() -> dict:
    if _owned_engine_server is not None:
        # The shell and engine share a process. Keep task/update interlocks
        # working even if its HTTP serving thread has failed or stopped.
        try:
            import web_app
            reason = web_app.reserve_app_shutdown()
            return {"ok": not reason, "errorCode": reason, "instanceId": web_app.INSTANCE_ID}
        except Exception:
            return {"ok": False, "errorCode": "BACKEND_STATE_UNKNOWN"}
    # Compatibility for a surviving old attached window: it owns no tasks.
    # It must never reserve/stop the other window's backend merely to close UI.
    return {"ok": True}


def _main_window_closing(*_args) -> bool:
    """上传中不允许误关主窗口；否则会留下客户看不见的孤儿任务。"""
    global _native_close_instance
    try:
        result = _native_close_reservation()
        reason = result.get("errorCode")
        if reason == "STEM_BUSY":
            _show_message("分轨任务仍在处理", "正在上传歌曲、提交分离或准备音轨，请等当前步骤完成后再退出，避免丢失处理回执。云端等待阶段可以退出，重新打开后查询原任务即可。")
            return False
        if reason == "DOWNLOAD_BUSY":
            _show_message("歌曲仍在下载", "请先等待下载完成，或在“Suno 下载”中点“取消”后再退出。")
            return False
        if reason == "UPLOAD_BUSY":
            _show_message("歌曲仍在上传", "请先等待上传完成，或点“停止”后再退出风聆Studio。")
            return False
        if reason == "UPDATE_BUSY":
            _show_message("软件正在更新", "请先等待更新完成，再退出风聆Studio。")
            return False
        if reason == "LIBRARY_DELETE_BUSY":
            _show_message("正在核对歌曲删除结果", "请等待歌曲移入 Suno 回收站的结果显示后再退出；当前删除没有被取消，不会重复提交。")
            return False
        if reason == "CLEANUP_BUSY":
            _show_message("正在停止清理", "已请求停止后续清理，请等待当前请求结束、结果显示后再退出。")
            return False
        if not result.get("ok"):
            _show_message("暂时不能退出", "无法确认后台任务状态，请稍后重试。")
            return False
        _native_close_instance = str(result.get("instanceId") or "")
    except Exception:
        return False
    _native_closing.set()
    _cancel_login_operations()
    return True


def _main_window_closed(*_args) -> None:
    """关闭主窗口时一并结束隐藏登录窗和本进程拥有的后台。"""
    global _native_cleanup_thread
    _native_closing.set()
    _cancel_login_operations()
    win = _login_window
    if win is not None:
        try:
            win.destroy()
        except Exception:
            pass
    server = _owned_engine_server
    if server is not None:
        def cleanup() -> None:
            try:
                import web_app
                web_app.shutdown_owned_server(server)
            except Exception:
                pass
        _native_cleanup_thread = threading.Thread(target=cleanup, daemon=False)
        _native_cleanup_thread.start()


_windows_instance_mutex = None


def _windows_first_instance() -> bool:
    """Windows：同一分发系列只允许一个风聆在运行（命名互斥量，进程退出自动释放）。"""
    global _windows_instance_mutex
    import ctypes
    name = f"Local\\FenglingStudio-{channel_config.DATA_SCOPE}"
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.restype = ctypes.c_void_p
    handle = kernel.CreateMutexW(None, False, name)
    already = ctypes.get_last_error() == 183  # ERROR_ALREADY_EXISTS
    if not handle:
        return True
    if already:
        kernel.CloseHandle(ctypes.c_void_p(handle))
        return False
    _windows_instance_mutex = handle
    return True


def _windows_installed_root() -> Optional[Path]:
    """正在运行的是安装版时返回安装目录；源码运行返回 None（不自动重开）。"""
    return compat.windows_install_root(HERE / "engine")


def _windows_release_instance_mutex() -> None:
    global _windows_instance_mutex
    handle, _windows_instance_mutex = _windows_instance_mutex, None
    if handle:
        try:
            import ctypes
            ctypes.WinDLL("kernel32").CloseHandle(ctypes.c_void_p(handle))
        except Exception:
            pass


def _windows_relaunch() -> int:
    """Windows 的「重新打开」：等旧后台退干净，先放开单实例锁，再用同一安装目录启动新进程。"""
    root = _windows_installed_root()
    if _native_cleanup_thread is not None:
        _native_cleanup_thread.join(timeout=12)
    if root is None or (_native_cleanup_thread is not None and _native_cleanup_thread.is_alive()) \
            or not manual_upgrade.port_is_free(PORT):
        _show_message("暂未重新打开", "旧后台尚未完全退出。请稍等后从开始菜单或桌面图标重新打开风聆Studio；没有清除卡密或登录。")
        return 2
    _windows_release_instance_mutex()
    subprocess.Popen(
        [str(root / "python" / "pythonw.exe"), str(root / "app.py")],
        cwd=str(root), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        close_fds=True, creationflags=0x00000008 | 0x00000200,  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    )
    return 0


def _windows_set_app_user_model_id() -> None:
    """任务栏按开始菜单快捷方式的身份显示风聆图标，而不是 Python 的图标。

    取值须与安装包快捷方式的 AppUserModelID 一致（packaging/windows/build_windows.py）。
    """
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            f"FenglingStudio.{str(channel_config.DATA_SCOPE)[:12]}")
    except Exception:
        pass


def _windows_startup(current_version: str) -> Optional[int]:
    """Windows 启动：不需要 Mac 的安装页、旧端口接管和进程签名核验。

    返回 None 表示继续打开窗口；返回整数表示直接以该退出码结束。
    """
    global _owned_engine_server
    _windows_set_app_user_model_id()
    if not _windows_first_instance():
        identity = _runtime_identity_info()
        if identity and _same_runtime_build(identity):
            result = _native_backend_request(
                "activate-window", {"instanceId": str(identity.get("instanceId") or "")})
            if result.get("ok"):
                return 0
        _show_message("风聆Studio 已在运行", "已有窗口正在启动或暂时没有响应，请稍候再点一次。为保护正在进行的任务，没有再创建第二个窗口。")
        return 2
    if not manual_upgrade.port_is_free(PORT):
        # 端口被别的程序占着：绝不结束它，换一个本软件自己的备用端口。
        _set_runtime_port(manual_upgrade.choose_fallback_port(
            manual_upgrade.FALLBACK_PORT_START, manual_upgrade.FALLBACK_PORT_END))
    _secure_auth_migration_once()
    login_security.load_or_create_secret(IN_APP_SECRET_FILE)
    _owned_engine_server = start_engine(attach_existing=False)
    if _owned_engine_server is None:
        raise RuntimeError("已有后台尚未完成启动。")
    import web_app
    web_app.set_native_activate_callback(_request_main_window_activation)
    return None


def main() -> int:
    global _owned_engine_server, _main_window
    if compat.IS_WINDOWS:
        current_app = None
        current_version = _current_version(None)
        restart_marker = None
        try:
            early_exit = _windows_startup(current_version)
        except Exception as exc:
            _show_startup_failure(exc, current_version)
            return 2
        if early_exit is not None:
            return early_exit
        return _run_main_window(current_app, current_version, restart_marker)
    current_app = _current_app_bundle()
    current_version = _current_version(current_app)
    restart_marker = manual_upgrade.read_restart_marker(current_version, None, current_app)
    if restart_marker:
        _set_runtime_port(restart_marker["expectedPort"])

    # 保险 2 必须先于后台、卡密和登录初始化：从 DMG 或系统隔离路径运行时，
    # 整个进程只显示安装页，绝不会静默连到仍占 23940 的旧后端。
    if current_app and manual_upgrade.is_install_only_path(current_app):
        installed_app = Path("/Applications") / f"{APP_NAME}.app"
        if manual_upgrade.launch_installed_copy_if_ready(
            current_app, current_version, installed_app
        ):
            return 0
        return _run_install_page(current_app, current_version)

    try:
        with manual_upgrade.exclusive_local_lock("startup", timeout=15.0):
            verified_legacy_family = _retire_legacy_port_instances(current_app)
            should_continue, attach_existing = _negotiate_startup(current_version, current_app)
            if not should_continue:
                return 0
            if attach_existing:
                if not _activate_verified_existing(current_version, current_app):
                    _show_message("风聆Studio 已在运行", "已有窗口正在启动或暂时没有响应，请稍候再点一次。为保护正在进行的任务，没有再创建第二个窗口。")
                    return 2
                return 0
            # 必须在确认旧进程已退出之后、启动 1.3 后端之前执行，避免边上传边删登录态。
            if not attach_existing:
                # 仅续跑 DMG 安装器已经写入的“同安装家族”迁移资格；
                # 没有资格标记的全新安装绝不扫描旧共享卡密。
                _migrate_scoped_channel_data(verified_legacy_family)
                _secure_auth_migration_once()
                # Initialize native IPC once under the startup lock, before
                # accepting concurrent native calls on a fresh installation.
                login_security.load_or_create_secret(IN_APP_SECRET_FILE)
            _owned_engine_server = start_engine(attach_existing=attach_existing)
            # The startup lock protects negotiation through callback setup.
            # If an outside process wins a bind race, do not create an attached UI.
            if _owned_engine_server is None:
                if _activate_verified_existing(current_version, current_app):
                    return 0
                raise RuntimeError("已有后台尚未完成启动。")
            import web_app
            web_app.set_native_activate_callback(_request_main_window_activation)
    except Exception as exc:
        _show_startup_failure(exc, current_version)
        return 2
    return _run_main_window(current_app, current_version, restart_marker)


def _mark_main_window_loaded(window) -> None:
    # Windows 的 WebView2 初始化/首屏绘制晚于本机 HTTP 服务。
    # 内容加载前不展示空白原生窗口；Mac 继续保持原来的显示时机。
    if compat.IS_WINDOWS:
        window.show()
    _native_window_ready.set()
    if _owned_engine_server is not None:
        import web_app
        web_app._NATIVE_UI_READY = True


def _windows_window_load_watchdog(window, timeout: float = 60.0) -> None:
    if window.events.loaded.wait(timeout):
        return
    if _native_closing.is_set():
        return
    _show_message("风聆Studio 界面未能加载",
                  "本机后台已启动，但窗口内容加载超时。请关闭后重试；若仍出现，请检查 Microsoft Edge WebView2 运行时。卡密、登录和历史没有清除。",
                  critical=True)
    window.destroy()


def _run_main_window(current_app: Optional[Path], current_version: str, restart_marker: Optional[dict]) -> int:
    global _main_window
    try:
        import webview
    except ImportError:
        sys.stderr.write("缺少 pywebview，请先运行：./.venv/bin/pip install pywebview\n")
        return 1
    threading.Thread(target=_token_refresher, daemon=True).start()
    main_w, main_h, main_min = compat.fit_window_size(1120, 780, (900, 600))
    main_x, main_y = compat.center_in_work_area(main_w, main_h)
    main_window = webview.create_window(
        ui_identity.title("风聆Studio"),
        BASE_URL + "/",
        width=main_w,
        height=main_h,
        x=main_x,
        y=main_y,
        min_size=main_min,
        js_api=JsApi(),
        # Windows：先藏起来等页面画好再显示；底色与 Windows 配色同色，刷新时不闪白。
        **({"hidden": True, "background_color": "#0B1220"} if compat.IS_WINDOWS else {}),
    )
    _main_window = main_window
    threading.Thread(target=_native_activation_worker, daemon=True).start()
    try:
        main_window.events.closing += _main_window_closing
        main_window.events.closed += _main_window_closed
        def mark_ui_ready():
            _mark_main_window_loaded(main_window)
        main_window.events.loaded += mark_ui_ready
    except Exception:
        pass
    if compat.IS_WINDOWS:
        threading.Thread(target=_windows_window_load_watchdog, args=(main_window,),
                         daemon=True, name="window-load-watchdog").start()
    # Scan only after the loaded event has made runtime health ready. Automatic
    # updater restarts keep their existing no-cleanup-prompt behavior.
    if not restart_marker and not compat.IS_WINDOWS:
        threading.Thread(target=_scan_old_copies_after_ready,
            args=(current_app, current_version), daemon=True, name="old-copy-scan").start()
    # 登录窗必须和主窗口一起在 webview.start 前创建；但只有经 1.3 验证的
    # 内置登录态才允许启动后静默续期，旧 Cookie/浏览器配对绝不会自动复活。
    _ensure_login_window(show=False)
    # private_mode=False：用持久化 datastore 保存 suno 登录 cookie，
    # 登录一次后退出重开仍保持登录态（点「登录 Suno」秒登、无需再输邮箱）。
    storage = WEBVIEW_STORAGE
    try:
        storage.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    webview.start(
        _refresh_token_after_gui_start,
        private_mode=False,
        storage_path=str(storage),
        icon=_native_icon_path(),
    )
    if _restart_requested and compat.IS_WINDOWS:
        return _windows_relaunch()
    if _restart_requested and current_app:
        if _native_cleanup_thread is not None:
            _native_cleanup_thread.join(timeout=12)
        if (_native_cleanup_thread is not None and _native_cleanup_thread.is_alive()) or not manual_upgrade.port_is_free(PORT):
            _show_message("暂未重新打开", "旧后台尚未完全退出。请稍等后从“应用程序”重新打开风聆Studio；没有清除卡密或登录。")
            return 2
        subprocess.Popen(["/usr/bin/open", "-n", str(current_app)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
