#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""构建渠道的单一运行时配置入口。

客户界面永远只看到“风聆Studio”。本模块只在本机内部把不同正式分发系列的
授权、数据、端口、更新和运行实例隔离开，避免同名 App 互相复用状态。
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Iterable

try:
    import build_config  # type: ignore
except Exception:
    build_config = None  # type: ignore


APP_NAME = "风聆Studio"
PRIMARY_INSTALL_FAMILY = "f65b387a901b4e709ec6ad247c03e7aa"
DEFAULT_LICENSE_API_URL = ""
DEFAULT_BUNDLE_ID = "com.fengling.studio.uploader"


def _text(name: str, fallback: str = "") -> str:
    value = getattr(build_config, name, fallback) if build_config is not None else fallback
    return str(value or fallback).strip()


def _ports(name: str) -> tuple[int, ...]:
    raw: Iterable[object] = getattr(build_config, name, ()) if build_config is not None else ()
    result: list[int] = []
    try:
        values = tuple(raw)
    except TypeError:
        values = ()
    for value in values:
        try:
            port = int(value)
        except (TypeError, ValueError):
            continue
        if 1024 <= port <= 65535 and port not in result:
            result.append(port)
    return tuple(result)


LICENSE_API_URL = _text("BUILD_API_URL", os.environ.get("SUNO_LICENSE_API_URL", DEFAULT_LICENSE_API_URL)).rstrip("/")
# 更新分发独立于卡密授权；历史包缺字段时沿用原检查入口。
# 不能用更新地址计算 AUTH_SCOPE，否则会让升级后的登录态丢失。
UPDATE_API_URL = _text("BUILD_UPDATE_API_URL", LICENSE_API_URL).rstrip("/")
INSTALL_FAMILY = _text("BUILD_INSTALL_FAMILY", PRIMARY_INSTALL_FAMILY)
DATA_SCOPE = _text("BUILD_DATA_SCOPE", INSTALL_FAMILY)
BUNDLE_ID = _text("BUILD_BUNDLE_ID", DEFAULT_BUNDLE_ID)
RUNTIME_BUILD_FINGERPRINT = _text("BUILD_RUNTIME_FINGERPRINT", "development")
AUTH_SERVICE_FINGERPRINT = _text("BUILD_AUTH_SERVICE_FINGERPRINT", "development")
BROWSER_HELPER_MODE = _text("BUILD_BROWSER_HELPER_MODE", "bundled").lower()
BROWSER_HELPER_STORE_URL = _text("BUILD_BROWSER_HELPER_STORE_URL", "")
CUSTOMER_SUPPORT_URL = _text("BUILD_CUSTOMER_SUPPORT_URL", "")
try:
    DEFAULT_PORT = int(getattr(build_config, "BUILD_DEFAULT_PORT", 23940))
except (TypeError, ValueError):
    DEFAULT_PORT = 23940
LEGACY_BUNDLE_IDS = tuple(
    str(value).strip()
    for value in (getattr(build_config, "BUILD_LEGACY_BUNDLE_IDS", ()) if build_config is not None else ())
    if str(value).strip()
)
LEGACY_PORTS = _ports("BUILD_LEGACY_PORTS")

if os.name == "nt":
    # Windows：%LOCALAPPDATA%\风聆Studio（用户私有、不随漫游同步）。
    _LOCAL_APP_DATA = os.environ.get("LOCALAPPDATA", "").strip()
    BASE_DATA_ROOT = (Path(_LOCAL_APP_DATA) if _LOCAL_APP_DATA else Path.home() / "AppData" / "Local") / APP_NAME
else:
    BASE_DATA_ROOT = Path.home() / "Library" / "Application Support" / APP_NAME
# 主渠道必须沿用原目录，保证既有客户卡密、历史和缓存无感保留；其它正式系列
# 使用各自不可读出渠道含义的 scope 子目录，物理隔离 license/history/runtime。
DATA_ROOT = (
    BASE_DATA_ROOT
    if DATA_SCOPE == PRIMARY_INSTALL_FAMILY
    else BASE_DATA_ROOT / "editions" / DATA_SCOPE
)

AUTH_SCOPE = hashlib.sha256(LICENSE_API_URL.lower().encode("utf-8")).hexdigest()[:16]
# 1.3 已经把登录态放在授权地址 hash 下。继续保留该位置，升级到新数据目录时
# 不要求既有客户重新登录，也不会与另一授权服务共用 Token/Cookie。
AUTH_DIR = BASE_DATA_ROOT / "auth" / AUTH_SCOPE
WEBVIEW_STORAGE = BASE_DATA_ROOT / "webview-auth" / AUTH_SCOPE


def apply_environment() -> None:
    """子模块 import 前强制写入当前构建的隔离环境，禁止继承旧进程配置。"""
    os.environ["SUNO_APP_ROOT"] = str(DATA_ROOT)
    os.environ["SUNO_LICENSE_API_URL"] = LICENSE_API_URL
    os.environ["SUNO_TOKEN_FILE"] = str(AUTH_DIR / "current_browser_token.json")
