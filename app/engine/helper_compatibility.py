"""Read-only helper compatibility presentation; never an authorization gate.

Version metadata describes the known legacy protocol. Readiness additionally
requires the current account's pairing and a live, account-bound stem capability.
The extension ID is self-reported and cannot prove where it was installed.
"""
import re


def safe_version(value):
    return value if isinstance(value, str) and re.fullmatch(r"\d{1,4}(?:\.\d{1,4}){1,3}", value) else ""


def update_guidance(kind="unknown"):
    if kind == "store":
        return "若通过 Chrome 商店安装，浏览器会检查更新；需要时在扩展管理页点击“更新”，再回风聆重新连接。无需重装风聆。"
    if kind == "manual":
        return "若为手动加载的助手，不会由商店自动更新；请使用官方提供的新版目录并在扩展管理页重新加载，再回风聆重新连接。无需重装风聆。"
    return "安装来源尚未确认。商店安装版由浏览器检查更新；手动加载版需使用官方新版目录并重新加载。更新后回风聆重新连接，无需重装风聆。"


def compatibility_view(helper, login, *, bound_version="", bound_pairing=False,
                       known_capabilities=(), stem_capable=False, app_version=""):
    helper = helper if isinstance(helper, dict) else {}
    login = login if isinstance(login, dict) else {}
    detected = helper.get("detected") is True
    paired = bool(bound_pairing)
    signed_in = bool(login.get("token") and login.get("accountVerified")
                     and not login.get("tokenLikelyExpired"))
    version = safe_version(bound_version) if paired else safe_version(helper.get("version"))
    capabilities = set(known_capabilities) if paired else set()
    kind = helper.get("reportedInstallKind") if detected else "unknown"
    kind = kind if kind in {"store", "manual"} else "unknown"
    # A recent heartbeat can be from another profile. Only associate its origin
    # hint when its version agrees with the currently authenticated pairing.
    if paired and version != safe_version(helper.get("version")):
        kind = "unknown"
    source = {"store": "未核实（检测到商店标识）", "manual": "未核实（检测到手动安装标识）",
              "unknown": "未知，当前协议未提供可核验安装来源"}[kind]
    stem_ready = bool(paired and signed_in and stem_capable)
    if not signed_in:
        basic_state, basic_message = "login-required", "请先连接 Suno 账号。"
    else:
        basic_state, basic_message = "available", "Suno 登录有效；上传、歌曲同步和下载继续使用原有通路。"
    if stem_ready:
        stem_state, stem_message = "available", "当前账号的网页分轨协作能力已确认。"
    elif not signed_in:
        stem_state, stem_message = "login-required", "请先完成 Suno 登录，再核对网页分轨协作。"
    elif not paired:
        stem_state, stem_message = "pair-required", "网页分轨协作需要连接当前浏览器的登录助手；已有上传和下载不受此提示限制。"
    elif version and "stem-web-handoff-v1" not in capabilities:
        stem_state, stem_message = "update-required", "当前助手缺少网页分轨协作能力，仅此功能需要更新助手；已有上传和下载不受影响。"
    else:
        stem_state, stem_message = "waiting-capability", "尚未收到当前账号的网页分轨协作能力；请保持已配对浏览器的 Suno 页面打开并重新检测，不必先重装助手。"
    connection = "paired" if paired else "detected" if detected else "not-detected"
    # No version number or guessed installation origin in the daily summary.
    if not signed_in:
        message = "助手已配对，等待 Suno 登录" if paired else "助手已检测到，尚未确认当前账号配对" if detected else "尚未检测到登录助手"
    elif stem_ready:
        message = "Suno 已连接；网页分轨协作可用"
    else:
        message = "Suno 已连接；" + stem_message
    return {
        "connection": connection, "sunoConnected": signed_in,
        "state": "ready" if stem_ready else "partial" if signed_in else "waiting",
        "message": message,
        "features": {"basic": {"state": basic_state, "message": basic_message},
                     "webStems": {"state": stem_state, "message": stem_message}},
        "details": {"appVersion": safe_version(app_version), "helperVersion": version,
                    "helperVersionSource": "paired-record" if paired else "recent-heartbeat",
                    "installationSource": source, "installationSourceVerified": False,
                    "reportedInstallKind": kind, "updateGuidance": update_guidance(kind)},
    }


def support_lines(view):
    """Rebuild copyable diagnostics from whitelisted values, not free-form input."""
    view = view if isinstance(view, dict) else {}
    details = view.get("details") if isinstance(view.get("details"), dict) else {}
    kind = details.get("reportedInstallKind")
    source = {"store": "未核实（检测到商店标识）", "manual": "未核实（检测到手动安装标识）"}.get(kind, "未知")
    connection = {"paired": "当前账号已配对", "detected": "检测到，当前账号配对未确认"}.get(view.get("connection"), "未检测到")
    features = view.get("features") if isinstance(view.get("features"), dict) else {}
    stems = features.get("webStems") if isinstance(features.get("webStems"), dict) else {}
    stem_state = {"available": "已确认", "update-required": "缺少所需能力", "pair-required": "待配对",
                  "login-required": "待登录", "waiting-capability": "待实时确认"}.get(stems.get("state"), "未知")
    return ["登录助手：" + connection,
            "助手版本：" + (safe_version(details.get("helperVersion")) or "未获取"),
            "助手安装来源：" + source,
            "网页分轨协作：" + stem_state,
            "助手更新说明：" + update_guidance(kind)]
