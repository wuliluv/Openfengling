"""「连接 Suno」三步引导：只读展示，从不参与鉴权、配对或上传判断。

客户最常见的困惑是“到底连上没有、卡在哪一步、下一步点哪里”。这里把
/api/status 已有的事实（浏览器、登录助手、Suno 登录）整理成固定三步，
每一步一个状态，整体只给一句下一步和一个动作。客服复制信息用同一份结果
生成，保证客户看到的和客服看到的是同一个结论。

浏览器端被拒的原因（例如浏览器里登录的是另一个 Suno 账号）原本只回给
登录助手，客户在软件里只能看到“等待登录”直到超时。LoginIssueRecorder
在内存里记住最近一次**已通过配对身份校验**的拒绝原因，供界面直接说明。
它不落盘，不保存 Token、Cookie、邮箱原文或配对身份。
"""
from __future__ import annotations

import os
import threading
import time
from typing import Any, Callable, Optional

ISSUE_TTL_SECONDS = 10 * 60

# 只接受已通过配对身份校验之后才会出现的拒绝原因；未鉴权请求（错误票据、
# 过期票据等）不记，避免任意本机页面伪造提示干扰客户。
_ISSUE_KINDS = {
    "account-conflict": "account-mismatch",
    "paired-account-conflict": "account-mismatch",
    "not-current-browser": "other-source",
}

_BROWSER_LABELS = {"chrome": "Chrome", "edge": "Edge"}


class LoginIssueRecorder:
    """线程安全地记住最近一次浏览器端登录被拒的原因（仅内存）。"""

    def __init__(self, ttl_seconds: float = ISSUE_TTL_SECONDS,
                 clock: Callable[[], float] = time.time):
        self._ttl = float(ttl_seconds)
        self._clock = clock
        self._lock = threading.Lock()
        self._issue: dict[str, Any] = {}

    def record(self, reason: str, *, incoming_label: str = "", browser_family: str = "") -> bool:
        kind = _ISSUE_KINDS.get(str(reason or ""))
        if not kind:
            return False
        label = str(incoming_label or "")
        family = str(browser_family or "").strip().lower()
        with self._lock:
            self._issue = {
                "kind": kind,
                "at": float(self._clock()),
                # 界面只显示已脱敏的账号标识（与已连接账号的显示方式相同）。
                "incomingLabel": label if len(label) <= 80 else "",
                "browserFamily": family if family in _BROWSER_LABELS else "",
            }
        return True

    def clear(self) -> None:
        with self._lock:
            self._issue = {}

    def current(self) -> dict[str, Any]:
        with self._lock:
            issue = dict(self._issue)
        if not issue:
            return {}
        age = max(0.0, float(self._clock()) - float(issue.get("at") or 0.0))
        if age > self._ttl:
            return {}
        issue.pop("at", None)
        issue["ageSeconds"] = int(age)
        return issue


def _step(step_id: str, label: str, state: str, text: str) -> dict[str, str]:
    return {"id": step_id, "label": label, "state": state, "text": text}


def connect_guide(status: Optional[dict[str, Any]], issue: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """根据当前状态生成三步引导。输入缺失时退化为“未连接”，绝不报绿。"""
    s = status if isinstance(status, dict) else {}
    helper = s.get("browserHelper") if isinstance(s.get("browserHelper"), dict) else {}
    browser = s.get("googleLoginBrowser") if isinstance(s.get("googleLoginBrowser"), dict) else {}
    issue = issue if isinstance(issue, dict) else {}

    token = s.get("token") is True
    verified = s.get("accountVerified") is True
    expired = s.get("tokenLikelyExpired") is True
    refreshable = s.get("loginRefreshAvailable") is True
    auth_kind = s.get("authKind") if s.get("authKind") in {"paired-browser", "in-app"} else ""
    connected = token and verified and not expired
    legacy = token and not verified
    email = auth_kind == "in-app" and token
    browser_ok = browser.get("supported") is True
    browser_name = str(browser.get("name") or "") if browser_ok else ""
    browser_short = browser_name.replace("Google ", "").replace("Microsoft ", "") or "浏览器"
    detected = helper.get("detected") is True
    compatible = helper.get("compatible") is True
    paired_now = detected and compatible and helper.get("currentPairing") is True
    helper_old = detected and not compatible
    helper_conflict = detected and bool(helper.get("migrationRequired") or helper.get("duplicateDetected"))
    # 2.8.1：旧的手动版助手在抢连接（软件拒绝了它，但它先拿走了票据）。
    foreign = helper.get("foreignHelperSeen") is True
    helper_known = s.get("helperKnown") is True or auth_kind == "paired-browser"
    issue_kind = str(issue.get("kind") or "")
    # 已连接时只在 Google 助手登录下提示换号：邮箱登录的客户不受某个旧浏览器页面干扰。
    mismatch = issue_kind == "account-mismatch" and not (
        token and verified and not expired and auth_kind != "paired-browser")
    other_source = issue_kind == "other-source" and not connected
    incoming = str(issue.get("incomingLabel") or "")
    skew = s.get("clockSkewSeconds")
    # Suno 会拒绝签发时间晚于本机时间 60 秒以上的登录；差 50 秒起提醒。
    clock_off = isinstance(skew, (int, float)) and not isinstance(skew, bool) and abs(skew) >= 50
    incoming_text = f"（{incoming}）" if incoming else ""

    # ① 浏览器
    if email:
        browser_step = _step("browser", "浏览器", "done", "邮箱登录不需要")
    elif browser_ok:
        browser_step = _step("browser", "浏览器", "done", browser_name)
    else:
        browser_step = _step("browser", "浏览器", "warn", "没找到 Chrome 或 Edge")

    # ② 登录助手
    if email:
        helper_step = _step("helper", "登录助手", "done", "邮箱登录不需要")
    elif not browser_ok:
        helper_step = _step("helper", "登录助手", "todo", "先装好 Chrome 或 Edge")
    elif helper_old:
        helper_step = _step("helper", "登录助手", "warn", "版本太旧，连不上")
    elif paired_now:
        # 助手已带着本次票据报到，说明这次连接用的那个能用；重复安装不再挡路。
        helper_step = _step("helper", "登录助手", "done", "已连上本次登录")
    elif foreign and not (token and verified and not expired):
        helper_step = _step("helper", "登录助手", "warn", "旧版手动助手在抢连接")
    elif helper_conflict:
        helper_step = _step("helper", "登录助手", "warn", "装了多个或旧版助手")
    elif detected:
        helper_step = _step("helper", "登录助手", "done", "已安装")
    elif connected and auth_kind == "paired-browser":
        helper_step = _step("helper", "登录助手", "done", "已连接")
    elif helper_known:
        helper_step = _step("helper", "登录助手", "todo", "装过，打开 Suno 时自动连上")
    else:
        helper_step = _step("helper", "登录助手", "current", "未检测到")

    # ③ Suno 账号
    label = str(s.get("accountLabel") or "")
    if connected:
        account_step = _step("account", "Suno 账号", "done", ("已连接 " + label) if label else "已连接")
    elif legacy:
        account_step = _step("account", "Suno 账号", "warn", "旧版本的登录，需重连一次")
    elif mismatch:
        account_step = _step("account", "Suno 账号", "warn", "浏览器里是另一个账号")
    elif clock_off and not email:
        account_step = _step("account", "Suno 账号", "warn", "电脑时间不准，登录会被拒")
    elif expired and refreshable:
        account_step = _step("account", "Suno 账号", "warn", "已过期，可一键恢复")
    elif expired:
        account_step = _step("account", "Suno 账号", "warn", "已过期，需重新连接")
    elif other_source:
        account_step = _step("account", "Suno 账号", "warn", "不是当前登录来源")
    elif paired_now:
        account_step = _step("account", "Suno 账号", "current", "等你在浏览器里登录")
    else:
        account_step = _step("account", "Suno 账号", "todo", "未连接")

    tip = ""
    if connected and mismatch:
        state, action = "connected-mismatch", "switch-account"
        next_text = ("浏览器里现在登录的是另一个 Suno 账号" + incoming_text + "，软件仍在用原账号。"
                     "要换成浏览器里的账号，点「断开 Suno 连接」后重新连接。")
    elif connected:
        state, action, next_text = "connected", "", ""
        if auth_kind == "paired-browser" and refreshable:
            tip = (f"{browser_short} 里开着一个 Suno 页面时，登录会自动续期；"
                   "关掉也没关系，过期时点「恢复 Suno 连接」即可。")
        elif auth_kind == "paired-browser":
            tip = (f"{browser_short} 里开着一个 Suno 页面时，登录会自动续期；"
                   "过期后点「连接 Suno 账号」→「Google 登录」重连一次。")
    elif legacy:
        state, action = "legacy", "connect"
        next_text = ("这是旧版本留下的登录状态，需要重新连接一次。点「连接 Suno 账号」"
                     "会先清掉它，卡密和上传历史都保留。")
    elif mismatch:
        state, action = "account-mismatch", "switch-account"
        next_text = ("浏览器里登录的 Suno 账号" + incoming_text + "和软件原来连接的不是同一个。"
                     "要用浏览器里这个账号：点「清除旧连接」再重新连接；要用原账号：在浏览器里切回原账号。")
    elif clock_off and not email:
        minutes = max(1, round(abs(skew) / 60))
        state, action = "clock-skew", ""
        if os.name == "nt":
            next_text = (f"这台电脑的时间{'快' if skew > 0 else '慢'}了约 {minutes} 分钟，Suno 会拒绝这个登录。"
                         "打开「设置 → 时间和语言 → 日期和时间」，打开「自动设置时间」，再重新连接。")
        else:
            next_text = (f"这台 Mac 的时间{'快' if skew > 0 else '慢'}了约 {minutes} 分钟，Suno 会拒绝这个登录。"
                         "打开「系统设置 → 通用 → 日期与时间」，打开「自动设置时间和日期」，再重新连接。")
    elif expired and refreshable:
        state, action = "expired-refreshable", "refresh"
        next_text = f"Suno 登录过期了。点「恢复 Suno 连接」，软件会在 {browser_short} 里打开 Suno 并自动续上。"
    elif expired and auth_kind == "in-app":
        state, action = "expired", "connect"
        next_text = "Suno 登录过期了。点「连接 Suno 账号」→「邮箱登录」重新登一次。"
    elif expired:
        state, action = "expired", "connect"
        next_text = "Suno 登录过期了。点「连接 Suno 账号」→「Google 登录」重新连一次。"
    elif other_source:
        state, action = "other-source", "connect"
        next_text = ("刚才回传登录的浏览器页面不是当前登录来源。要改用这个浏览器，"
                     "点「连接 Suno 账号」→「Google 登录」重新连接一次。")
    elif not browser_ok:
        state, action = "no-browser", "download-chrome"
        next_text = "Google 登录要用 Chrome 或 Edge。先装 Chrome（免费），或者直接用「邮箱登录」。"
    elif helper_old:
        state, action = "helper-blocked", "manage-extensions"
        next_text = ("浏览器里的登录助手太旧，连不上。打开扩展管理页删掉它，"
                     "再点「安装 Google 登录助手」装商店版（以后会自动更新）。")
    elif paired_now:
        state, action = "waiting-login", ""
        next_text = "登录助手已连上。请在刚打开的 Suno 页面登录你的账号，登录后这里会自动显示已连接。"
    elif foreign:
        state, action = "helper-blocked", "manage-extensions"
        next_text = ("浏览器里还装着旧的手动版风聆登录助手，它会抢走这次连接。打开扩展管理页，"
                     "删掉写着「已从其他来源安装」或「已解压」的风聆登录助手，只留来源是「Chrome 网上应用店」的那个，"
                     "刷新 Suno 页面后再点「Google 登录」。")
    elif helper_conflict and helper.get("migrationRequired"):
        state, action = "helper-blocked", "manage-extensions"
        next_text = ("浏览器里装了多个风聆登录助手。打开扩展管理页，只留来源是「Chrome 网上应用店」的那个，"
                     "删掉写着「已从其他来源安装」的旧版，再点「Google 登录」。")
    elif helper_conflict:
        state, action = "helper-blocked", "manage-extensions"
        next_text = ("同一个浏览器里检测到不止一个风聆登录助手。打开扩展管理页，只保留一个"
                     "（优先保留来源是「Chrome 网上应用店」的那个），再点「Google 登录」。")
    elif detected or helper_known:
        state, action = "ready", "connect"
        next_text = "点「连接 Suno 账号」→「Google 登录」，软件会打开 Suno，助手会自动连上。"
    else:
        state, action = "helper-missing", "install-helper"
        next_text = ("Google 登录要先装一次「风聆Studio 登录助手」（免费，只装一次）：点上面「安装 Google 登录助手」，"
                     "装好后点「已安装，继续连接 Suno」。不用 Google 账号的，选「邮箱登录」。")

    # 2.8.1：Chrome 只在所有 Suno 标签都关掉后才给助手装新版，而软件又让客户留着 Suno 页面，
    # 新版助手可能一拖好几天。版本落后时明确告诉客户怎么让它更新。
    if not email and _helper_outdated(helper):
        tip = (f"登录助手有新版本 {helper.get('latestVersion')}。Chrome 会在所有 Suno 标签都关掉后自动更新："
               f"关掉 Suno 标签等 10 秒再打开，或者重启 {browser_short}。")

    steps = [browser_step, helper_step, account_step]
    stuck = next((index for index, step in enumerate(steps, 1) if step["state"] in {"warn", "current"}), 0)
    if connected and not mismatch:
        stuck = 0
    return {
        "state": state,
        "connected": connected,
        "steps": steps,
        "stuckStep": stuck,
        "next": next_text,
        "action": action,
        "tip": tip,
    }


def _version_parts(value: Any) -> tuple[int, ...]:
    parts = str(value or "").split(".")
    if not 1 <= len(parts) <= 4 or not all(part.isdigit() and len(part) <= 4 for part in parts):
        return ()
    return tuple(int(part) for part in parts) + (0,) * (4 - len(parts))


def _helper_outdated(helper: dict[str, Any]) -> bool:
    if helper.get("detected") is not True or helper.get("compatible") is not True:
        return False
    current, latest = _version_parts(helper.get("version")), _version_parts(helper.get("latestVersion"))
    return bool(current and latest and current < latest)


_ISSUE_SUPPORT = {"account-mismatch": "浏览器账号与原连接不一致", "other-source": "不是当前登录来源"}


def support_lines(guide: Optional[dict[str, Any]], status: Optional[dict[str, Any]] = None,
                  issue: Optional[dict[str, Any]] = None) -> list[str]:
    """客服复制用：只由白名单字段重建，不含账号标识、Token、Cookie 或路径。"""
    guide = guide if isinstance(guide, dict) else {}
    s = status if isinstance(status, dict) else {}
    issue = issue if isinstance(issue, dict) else {}
    steps = guide.get("steps") if isinstance(guide.get("steps"), list) else []
    names = {"browser": "浏览器", "helper": "登录助手", "account": "Suno 账号"}
    marks = {"done": "✓", "current": "→", "warn": "!", "todo": "·"}
    stuck = int(guide.get("stuckStep") or 0)
    if guide.get("connected") and not stuck:
        headline = "已连接"
    elif 1 <= stuck <= len(steps) and isinstance(steps[stuck - 1], dict):
        headline = f"卡在第 {stuck} 步（{names.get(steps[stuck - 1].get('id'), '未知')}）"
    else:
        headline = "未连接"
    auth_kind = s.get("authKind")
    method = {"paired-browser": "Google 登录助手", "in-app": "软件内邮箱登录"}.get(auth_kind, "未连接")
    lines = ["", "连接 Suno 体检：" + headline, "登录方式：" + method]
    for step in steps:
        if not isinstance(step, dict):
            continue
        step_text = str(step.get("text") or "")
        if step.get("id") == "account" and step_text.startswith("已连接"):
            step_text = "已连接"  # 不把账号标识带进客服复制内容
        lines.append("{} {}：{}".format(marks.get(step.get("state"), "·"),
                                        names.get(step.get("id"), "未知"), step_text))
    lines.append("可一键恢复登录：" + ("是" if s.get("loginRefreshAvailable") is True else "否"))
    if issue.get("kind") in _ISSUE_SUPPORT:
        minutes = max(1, int(issue.get("ageSeconds") or 0) // 60)
        lines.append(f"最近一次浏览器端被拒：{_ISSUE_SUPPORT[issue['kind']]}（约 {minutes} 分钟内）")
    else:
        lines.append("最近一次浏览器端被拒：无")
    lines.append("已断开标记：" + ("有" if s.get("captureBlocked") is True else "无"))
    lines.append("本机曾配对浏览器：" + ("是" if s.get("helperKnown") is True else "否"))
    return lines


__all__ = ["LoginIssueRecorder", "connect_guide", "support_lines", "ISSUE_TTL_SECONDS"]
