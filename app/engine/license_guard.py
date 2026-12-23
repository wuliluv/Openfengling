#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
LicenseGuard —— 客户端多点校验（风聆上传器 Mac 版）
====================================================
移植自 Win 2.3.2 scripts/license_guard.py，剥掉 Win 特有依赖，并加上
**软/硬双模式安全阀**（这是 Mac 版与 Win 版最大的区别）。

设计目标：让破解者不能"改一处函数返回 True"就完事，必须找全并改掉多个
独立 checkpoint，且要懂 HMAC token 怎么伪造。

工作流：
  1) 启动时调一次 `initialize()`：检查 build_config 水印 + 在线 verify 卡密 +
     签发 5 个独立 HMAC token 到模块级混淆全局变量。
  2) 在关键函数入口分别调用 `check_split()` / `check_upload()` /
     `check_assemble()` / `check_api()` / `check_main()` —— 每个 checkpoint
     校验**不同的 token 变量**。破解必须找全所有 checkpoint。
  3) Token TTL 到期自动重新在线 verify（保证服务端能远程吊销已发出的 token）。

────────────────────────────────────────────────────────────────────────
🛡️ 安全阀（本 Mac 版新增，最重要）
    环境变量 SUNO_GUARD_ENFORCE：
      * 不为 "1"（默认）→ **软模式**：校验失败只 log 告警，绝不终止进程。
        保证已激活正版用户在网络抖动 / token 问题时**绝不被误杀**。
      * == "1" → **硬模式**：校验失败按 Win 版行为 raise LicenseGuardError
        （SystemExit）终止进程。正式运营构建可开启这个开关。
    另外 SUNO_GUARD_DISABLE == "1" 可整体关闭 guard（连 initialize 都跳过），
    仅调试用。
────────────────────────────────────────────────────────────────────────
"""
from __future__ import annotations

import hashlib
import hmac
import os
import sys
import threading
import time
from typing import Optional

# ── build_config（水印）─────────────────────────────────────────────────────
# 由编译脚本生成。运行时若缺失或字段空 → 硬模式拒绝放行 / 软模式仅告警。
try:
    import build_config  # type: ignore
except Exception:
    build_config = None  # type: ignore

try:
    import license_client  # type: ignore
except Exception:
    license_client = None  # type: ignore


# ── 异常 ────────────────────────────────────────────────────────────────────
class LicenseGuardError(SystemExit):
    """以 SystemExit 抛出，让进程立刻死掉（仅硬模式抛）。"""


# ── 模式开关 ────────────────────────────────────────────────────────────────
def _enforce() -> bool:
    """硬模式（真拦截）？默认关。"""
    return os.environ.get("SUNO_GUARD_ENFORCE", "") == "1"


def _disabled() -> bool:
    """整体关闭 guard（连 initialize 都不做），仅调试用。"""
    return os.environ.get("SUNO_GUARD_DISABLE", "") == "1"


def _warn(code: str, detail: str = "") -> None:
    """软模式统一告警出口：友好中文、不露 traceback。
    默认（软模式分发版）**不往 stdout 刷**——否则会污染对客户的进度日志。
    只有硬模式，或显式设 SUNO_GUARD_VERBOSE=1 调试时才输出。
    """
    if not (_enforce() or os.environ.get("SUNO_GUARD_VERBOSE", "") == "1"):
        return
    msg = f"[授权守卫] 校验提示 {code}"
    if detail:
        msg += f"：{detail}"
    try:
        print(msg, flush=True)
    except Exception:
        pass


def _fail(code: str, detail: str = "") -> None:
    """
    统一失败出口：
      * 硬模式 → raise LicenseGuardError 终止进程。
      * 软模式 → 只 _warn，不终止（正版用户绝不被误杀）。
    """
    if _enforce():
        raise LicenseGuardError(f"{code}: {detail}" if detail else code)
    _warn(code, detail)


# ── 内部状态 ─────────────────────────────────────────────────────────────────
_LOCK = threading.Lock()
_STATE = {
    "initialized": False,
    "verified_at": 0,
    "license_key": "",
    "machine_id": "",
    "verify_count": 0,
    "process_start": time.time(),
    "failed_refresh": 0,
}

# 5 个独立的全局校验变量 —— 每个 checkpoint 校验不同的一个。
# 名字故意混淆（仅靠名字看不出来谁是谁）。攻击者改一个不够。
_X1A: Optional[str] = None  # split    / 切片入口
_X2B: Optional[str] = None  # upload   / 上传入口
_X3C: Optional[str] = None  # assemble / Studio 拼装
_X4D: Optional[str] = None  # api      / SunoClient HTTP
_X5E: Optional[str] = None  # main     / 主循环每首歌之前

_TOKEN_TTL_SEC = 86400       # 长任务期间不因短暂网络抖动反复中断
_MAX_FAILED_REFRESH = 2      # 连续 refresh 失败次数 → 硬模式终止


# ── 派生密钥（HMAC 主秘钥）─────────────────────────────────────────────────
def _derive_secret() -> bytes:
    """
    HMAC 主密钥的派生函数。基于：
      * build_config.BUILD_SIGNATURE（编译时写入的构建水印，每次打包可不同）
      * 进程当前用户名（让攻击者 dump 出来的 token 换机器/换用户后失效）
    正式包是明文 .py（没有 PyArmor 或字节码加密），水印和本函数都读得到：
    它不是机密，挡不住能改包内文件的人，绝不能当服务端认证用。
    """
    sig = ""
    if build_config is not None:
        sig = getattr(build_config, "BUILD_SIGNATURE", "") or ""
    parts = [
        sig.encode("utf-8"),
        # Mac 用 USER；保留 USERNAME 兜底以兼容异常环境
        (os.environ.get("USER") or os.environ.get("USERNAME") or "").encode("utf-8"),
        b"sg-v1",  # 版本魔数
    ]
    h = hashlib.sha256()
    for p in parts:
        h.update(p)
        h.update(b"|")
    return h.digest()


def _make_token(checkpoint: str, secret: bytes, ts: int) -> str:
    payload = f"{checkpoint}|{ts}|{_STATE['license_key']}".encode("utf-8")
    return hmac.new(secret, payload, hashlib.sha256).hexdigest()


def _verify_token(checkpoint: str, token: Optional[str]) -> bool:
    if not _STATE["initialized"]:
        return False
    if not token or len(token) != 64:
        return False
    try:
        secret = _derive_secret()
        ts = int(_STATE["verified_at"])
        expected = _make_token(checkpoint, secret, ts)
        return hmac.compare_digest(token, expected)
    except Exception:
        return False


# ── 编译水印校验 ────────────────────────────────────────────────────────────
def _check_build_config() -> bool:
    """build_config 缺任意必要字段 → 失败。返回 True=通过。"""
    if build_config is None:
        _fail("LG-01", "缺少 build_config 模块（.app 被改？）")
        return False
    required = ("BUILD_RELEASE_ID", "BUILD_TIMESTAMP", "BUILD_SIGNATURE", "BUILD_API_URL")
    for name in required:
        if not getattr(build_config, name, None):
            _fail("LG-02", f"build_config.{name} 未填")
            return False
    return True


def _do_verify_and_issue() -> bool:
    """完成一次完整 verify 并签发新一批 token。已在锁内。返回 True=成功。"""
    global _X1A, _X2B, _X3C, _X4D, _X5E
    if license_client is None:
        _fail("LG-09", "授权模块未就绪")
        return False
    try:
        # Windows 上传子进程：主进程刚验证过就沿用，避免同一时刻两次联网验证、争抢授权文件。
        reuse = getattr(license_client, "recent_parent_verification", None)
        result = reuse() if callable(reuse) else None
        if result is None:
            result = license_client.verify_license()
    except Exception as e:
        # 网络抖动 / 卡密接口异常。软模式：不拦，让正版用户照常跑。
        _STATE["failed_refresh"] = int(_STATE.get("failed_refresh", 0)) + 1
        if _STATE["failed_refresh"] > _MAX_FAILED_REFRESH:
            _fail("LG-10", f"卡密校验连续失败 — {e}")
        else:
            _warn("LG-10", f"卡密校验暂时失败（第 {_STATE['failed_refresh']} 次，软模式放行）— {e}")
        return False
    if not getattr(result, "ok", False):
        _fail("LG-11", f"卡密无效 — {getattr(result, 'message', '')}")
        return False

    ts = int(time.time())
    _STATE["initialized"] = True
    _STATE["verified_at"] = ts
    try:
        _STATE["license_key"] = license_client.current_license_key()
    except Exception:
        _STATE["license_key"] = ""
    try:
        _STATE["machine_id"] = license_client.machine_id()
    except Exception:
        _STATE["machine_id"] = ""
    _STATE["verify_count"] += 1
    _STATE["failed_refresh"] = 0
    secret = _derive_secret()
    _X1A = _make_token("x1a", secret, ts)
    _X2B = _make_token("x2b", secret, ts)
    _X3C = _make_token("x3c", secret, ts)
    _X4D = _make_token("x4d", secret, ts)
    _X5E = _make_token("x5e", secret, ts)
    return True


def initialize() -> None:
    """启动调一次。整个函数吞异常，绝不让 guard 把主服务搞崩。"""
    if _disabled():
        _warn("LG-00", "guard 已被 SUNO_GUARD_DISABLE 关闭（调试模式）")
        return
    try:
        with _LOCK:
            if not _check_build_config():
                return
            _do_verify_and_issue()
        mode = "硬模式(ENFORCE)" if _enforce() else "软模式(默认，失败不拦)"
        _warn("LG-OK", f"已初始化 · {mode} · {current_state_summary()}")
    except LicenseGuardError:
        # 硬模式下水印/卡密不过 → 让它继续冒泡终止进程
        raise
    except Exception as e:
        _warn("LG-99", f"initialize 异常（软模式忽略）— {e}")


def _maybe_refresh() -> None:
    """token 过期就强制重新 verify，让服务端有机会吊销已发出的 token。"""
    if _disabled():
        return
    now = time.time()
    if not _STATE["initialized"]:
        # 启动时没成功 initialize（比如当时离线）。软模式：不拦。
        _fail("LG-12", "guard 未初始化")
        return
    if now - _STATE["verified_at"] <= _TOKEN_TTL_SEC:
        return
    with _LOCK:
        if now - _STATE["verified_at"] <= _TOKEN_TTL_SEC:
            return
        _do_verify_and_issue()


def _checkpoint(name: str, token: Optional[str], code: str) -> None:
    """单个 checkpoint 的统一实现：刷新 + 校验 token；失败走 _fail（软/硬）。"""
    if _disabled():
        return
    try:
        _maybe_refresh()
    except LicenseGuardError:
        raise
    except Exception as e:
        _warn(code, f"刷新异常（软模式放行）— {e}")
        return
    if not _verify_token(name, token):
        _fail(code, f"{name} checkpoint 校验未通过")


# ── 5 个 checkpoint ─────────────────────────────────────────────────────────
def check_split() -> None:
    """切片入口（split_wav）调用。"""
    _checkpoint("x1a", _X1A, "LG-20")


def check_upload() -> None:
    """上传入口（upload_all_with_recovery）调用。"""
    _checkpoint("x2b", _X2B, "LG-21")


def check_assemble() -> None:
    """Studio 拼装入口（assemble_render）调用。"""
    _checkpoint("x3c", _X3C, "LG-22")


def check_api() -> None:
    """SunoClient HTTP 请求前调用。"""
    _checkpoint("x4d", _X4D, "LG-23")


def check_main() -> None:
    """main 主循环每首歌之前调用。"""
    _checkpoint("x5e", _X5E, "LG-24")


# ── 状态查询（仅 debug 用，不参与校验逻辑）─────────────────────────────────
def is_initialized() -> bool:
    return bool(_STATE["initialized"])


def current_state_summary() -> str:
    if not _STATE["initialized"]:
        return "[guard] 未初始化"
    key = _STATE["license_key"] or ""
    return (
        f"license={key[:8]}... "
        f"release={getattr(build_config, 'BUILD_RELEASE_ID', '?')} "
        f"verified_at={_STATE['verified_at']} "
        f"verify_count={_STATE['verify_count']}"
    )


def build_release_id() -> str:
    return getattr(build_config, "BUILD_RELEASE_ID", "") if build_config else ""
