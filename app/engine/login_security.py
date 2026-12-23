#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""风聆Studio 本机登录桥安全组件。

浏览器扩展与桌面 App 通过 127.0.0.1 通信。localhost 只能证明请求来自
本机，不能证明请求来自当前 macOS 用户、当前浏览器 Profile 或当前安装实例。
本模块提供：

* App 内置登录窗专用的持久随机密钥；
* 浏览器扩展一次性配对码和每个 Profile 独立的客户端密钥；
* 只保存密钥哈希的本地配对记录；
* 账号 subject 与浏览器客户端的稳定绑定。

真 Suno Token 不进入本模块，也不会写进配对文件。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import platform_compat as compat
import re
import secrets
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable


PAIR_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
PAIR_CODE_LENGTH = 8
PAIR_TTL_SECONDS = 300
PAIR_MAX_ATTEMPTS = 5
CLIENT_ID_RE = re.compile(r"^[0-9a-f]{32}$")
CLIENT_SECRET_RE = re.compile(r"^[A-Za-z0-9_-]{40,96}$")
# v1 is the shipped 0.7.3/0.7.4 wire contract, not the app release number.
# Additive app changes must not raise its minimum helper version.
BRIDGE_PROTOCOL_VERSION = 1


def helper_capabilities(version: str) -> frozenset[str]:
    """Known legacy capabilities; never an authentication/permission decision."""
    if not isinstance(version, str) or not re.fullmatch(r"\d{1,4}(?:\.\d{1,4}){1,3}", version):
        return frozenset()
    parts = tuple(int(part) for part in version.split("."))
    parts += (0,) * (4 - len(parts))
    if parts < (0, 7, 3, 0):
        return frozenset()
    supported = {"token-transfer", "open-song"}
    if parts >= (0, 7, 4, 0):
        supported.update({"refresh-login", "login-status"})
    if parts >= (0, 7, 5, 0):
        supported.add("stem-web-handoff-v1")
    return frozenset(supported)


def _atomic_private_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | compat.O_NOFOLLOW
    fd = compat.os_open(temporary, flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


def write_private_json(path: Path, value: dict[str, Any]) -> None:
    """以 0600 权限原子写入本机鉴权状态。"""
    _atomic_private_text(
        Path(path),
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True),
    )


def load_or_create_secret(path: Path) -> str:
    """读取或创建仅当前 macOS 用户可读的 App 内置登录密钥。"""
    try:
        current = path.read_text(encoding="utf-8").strip()
        if CLIENT_SECRET_RE.fullmatch(current):
            return current
    except Exception:
        pass
    candidate = secrets.token_urlsafe(48)
    try:
        _atomic_private_text(path, candidate)
    except Exception:
        # 另一个同版本进程可能刚好先创建成功；优先复用赢家。
        try:
            current = path.read_text(encoding="utf-8").strip()
            if CLIENT_SECRET_RE.fullmatch(current):
                return current
        except Exception:
            pass
        raise
    return candidate


def secret_hash(secret: str) -> str:
    return hashlib.sha256(str(secret or "").encode("utf-8")).hexdigest()


class BrowserBridgeManager:
    """管理浏览器 Profile 与当前风聆安装实例的配对关系。"""

    def __init__(self, state_file: Path):
        self.state_file = Path(state_file)
        self._lock = threading.RLock()
        self._pending_hash = ""
        self._pending_ticket = ""
        self._pending_expires_at = 0.0
        self._pending_attempts_left = 0
        # 同一张错误票据反复报到只扣一次：另一个浏览器个人资料里残留的旧连接页
        # 会每隔几秒带着同一张旧票报到，若每次都扣，约 20 秒就把本次尝试次数耗光，
        # 客户只能看到“尝试次数已用完”。重复的同一张错票不提供任何新的猜测信息，
        # 每个不同的错误票据仍照常扣次数，防猜测预算不变。
        self._failed_ticket_hashes: set[str] = set()

    def _count_wrong_ticket(self, pair_ticket: str) -> None:
        digest = secret_hash(pair_ticket)
        if digest in self._failed_ticket_hashes:
            return
        self._failed_ticket_hashes.add(digest)
        self._pending_attempts_left -= 1

    def _load(self) -> dict[str, Any]:
        state = _read_json(self.state_file)
        clients = state.get("clients")
        if not isinstance(clients, dict):
            clients = {}
        return {"schema": 1, "clients": clients}

    def _save(self, state: dict[str, Any]) -> None:
        _atomic_private_text(
            self.state_file,
            json.dumps(state, ensure_ascii=False, indent=2),
        )

    def start_pairing(
        self, port: int, ttl_seconds: int = PAIR_TTL_SECONDS, *, reuse_pending: bool = False
    ) -> dict[str, Any]:
        with self._lock:
            now = time.time()
            # 普通重复点击只继续当前未消费票据。不能补回尝试预算或延长 TTL；
            # 已消费/撤销的票据没有 pending hash，绝不用于授权另一个 identity。
            if (reuse_pending and self._pending_hash and self._pending_ticket
                    and self._pending_ticket.startswith(f"{int(port)}-")
                    and self._pending_expires_at > now):
                locked = self._pending_attempts_left <= 0
                return {
                    "ticket": "" if locked else self._pending_ticket,
                    "expiresAt": int(self._pending_expires_at),
                    "expiresInSeconds": max(0, int(self._pending_expires_at - now)),
                    "reused": True,
                    "locked": locked,
                }
            code = "".join(secrets.choice(PAIR_ALPHABET) for _ in range(PAIR_CODE_LENGTH))
            ticket = f"{int(port)}-{code}"
            self._pending_hash = secret_hash(ticket)
            self._pending_ticket = ticket
            self._pending_expires_at = now + max(30, int(ttl_seconds))
            self._pending_attempts_left = PAIR_MAX_ATTEMPTS
            self._failed_ticket_hashes = set()
            return {
                "ticket": ticket,
                "expiresAt": int(self._pending_expires_at),
                "expiresInSeconds": max(30, int(ttl_seconds)),
                "reused": False,
            }

    @staticmethod
    def credentials_valid(client_id: str, client_secret: str) -> bool:
        return bool(
            CLIENT_ID_RE.fullmatch(str(client_id or ""))
            and CLIENT_SECRET_RE.fullmatch(str(client_secret or ""))
        )

    def authenticate(
        self,
        client_id: str,
        client_secret: str,
        pair_ticket: str = "",
    ) -> tuple[bool, str, bool]:
        """返回 (通过, 原因, 是否本次新配对)。"""
        client_id = str(client_id or "").lower()
        client_secret = str(client_secret or "")
        pair_ticket = str(pair_ticket or "").strip().upper()
        if not self.credentials_valid(client_id, client_secret):
            return False, "invalid-client", False

        with self._lock:
            state = self._load()
            clients = state["clients"]
            existing = clients.get(client_id)
            if isinstance(existing, dict):
                expected = str(existing.get("secretHash") or "")
                if expected and hmac.compare_digest(expected, secret_hash(client_secret)):
                    return True, "paired", False
                return False, "invalid-client", False

            if not pair_ticket:
                return False, "pairing-required", False
            if time.time() > self._pending_expires_at or not self._pending_hash:
                return False, "pairing-expired", False
            if self._pending_attempts_left <= 0:
                return False, "pairing-locked", False
            if not hmac.compare_digest(self._pending_hash, secret_hash(pair_ticket)):
                self._count_wrong_ticket(pair_ticket)
                return False, "pairing-code-invalid", False
            self._pending_attempts_left -= 1

            clients[client_id] = {
                "secretHash": secret_hash(client_secret),
                "accountSubject": "",
                "pairedAt": int(time.time()),
            }
            self._save(state)
            self._pending_hash = ""
            self._pending_ticket = ""
            self._pending_expires_at = 0.0
            self._pending_attempts_left = 0
            return True, "paired-now", True

    def observe(
        self,
        client_id: str,
        client_secret: str,
        pair_ticket: str = "",
    ) -> tuple[bool, str]:
        """只确认助手身份，不消耗正确配对码，也不建立/修改配对。

        登录助手会在读取 Suno 登录态之前先报到，让客户端能立即区分
        “助手没装”与“助手已装、正在等用户登录”。这里绝不能调用
        :meth:`authenticate`，否则会提前消耗一次性配对码，导致断开连接后的
        安全阻断无法由真正的 token 回传解除。错误票据仍计入
        有限尝试次数，避免心跳接口变成无限猜测入口。
        """
        client_id = str(client_id or "").lower()
        client_secret = str(client_secret or "")
        pair_ticket = str(pair_ticket or "").strip().upper()
        if not self.credentials_valid(client_id, client_secret):
            return False, "invalid-client"

        with self._lock:
            state = self._load()
            existing = state["clients"].get(client_id)
            if isinstance(existing, dict):
                expected = str(existing.get("secretHash") or "")
                if not expected or not hmac.compare_digest(expected, secret_hash(client_secret)):
                    return False, "invalid-client"
                # 已配对 Profile 的普通心跳只能证明“助手还在”，
                # 不能代表它就是用户刚打开的这次 Google 登录。
                # 只有同时带上当前有效配对票据，才返回 paired-current。
                if not pair_ticket:
                    return True, "paired"
                if time.time() > self._pending_expires_at or not self._pending_hash:
                    return False, "pairing-expired"
                if self._pending_attempts_left <= 0:
                    return False, "pairing-locked"
                if not hmac.compare_digest(self._pending_hash, secret_hash(pair_ticket)):
                    self._count_wrong_ticket(pair_ticket)
                    return False, "pairing-code-invalid"
                return True, "paired-current"

            if not pair_ticket:
                return False, "pairing-required"
            if time.time() > self._pending_expires_at or not self._pending_hash:
                return False, "pairing-expired"
            if self._pending_attempts_left <= 0:
                return False, "pairing-locked"
            if not hmac.compare_digest(self._pending_hash, secret_hash(pair_ticket)):
                self._count_wrong_ticket(pair_ticket)
                return False, "pairing-code-invalid"
            return True, "pairing-ready"

    def inspect_capture(self, client_id: str, client_secret: str, pair_ticket: str,
                        account_subject: str, *, count_failure: bool = True) -> tuple[bool, str, bool, bool]:
        """Validate a capture without creating a client or consuming its ticket.

        The caller serializes account/token commits with restart and disconnect.
        A valid retry after storage failure must retain its original ticket.
        """
        client_id = str(client_id or "").lower()
        pair_ticket = str(pair_ticket or "").strip().upper()
        if not self.credentials_valid(client_id, client_secret) or not account_subject:
            return False, "invalid-client", False, False
        with self._lock:
            client = self._load()["clients"].get(client_id)
            existing = isinstance(client, dict)
            if existing:
                if not hmac.compare_digest(str(client.get("secretHash") or ""), secret_hash(client_secret)):
                    return False, "invalid-client", False, False
                bound = str(client.get("accountSubject") or "")
                if bound and bound != account_subject:
                    return False, "paired-account-conflict", False, False
            current = bool(pair_ticket and self._pending_hash
                           and time.time() <= self._pending_expires_at
                           and self._pending_attempts_left > 0
                           and hmac.compare_digest(self._pending_hash, secret_hash(pair_ticket)))
            if existing:
                return True, "paired", False, current
            if not pair_ticket:
                return False, "pairing-required", False, False
            if not self._pending_hash or time.time() > self._pending_expires_at:
                return False, "pairing-expired", False, False
            if self._pending_attempts_left <= 0:
                return False, "pairing-locked", False, False
            if not current:
                if count_failure:
                    self._count_wrong_ticket(pair_ticket)
                return False, "pairing-code-invalid", False, False
            return True, "paired-now", True, True

    def commit_capture(self, client_id: str, client_secret: str, pair_ticket: str,
                       account_subject: str, version: str, persist: Callable[[], None],
                       *, require_current: bool = False) -> None:
        """Commit authenticated identity and token, then consume the matching ticket.

        Identity is saved first so a token can never claim an unpersisted binding.
        On token-storage failure the authenticated identity may already exist, but
        its current ticket remains reusable; no successful capture is reported.
        """
        client_id = str(client_id or "").lower()
        pair_ticket = str(pair_ticket or "").strip().upper()
        with self._lock:
            ok, _reason, new_client, current = self.inspect_capture(
                client_id, client_secret, pair_ticket, account_subject, count_failure=False)
            if not ok or (require_current and not current):
                raise RuntimeError("登录连接已变化，请重新连接。")
            state = self._load()
            client = dict(state["clients"].get(client_id) or {})
            if new_client:
                client.update(secretHash=secret_hash(client_secret), pairedAt=int(time.time()))
            client["accountSubject"] = account_subject
            if helper_capabilities(version):
                client["helperVersion"] = version
            if state["clients"].get(client_id) != client:
                state["clients"][client_id] = client
                self._save(state)
            persist()
            if current:
                self.cancel_pairing()

    def pending_pairing_deadline(self) -> float:
        """Non-secret display metadata; never establishes a browser pairing."""
        with self._lock:
            return float(self._pending_expires_at) if self._pending_hash and self._pending_attempts_left > 0 else 0.0

    def cancel_pairing(self) -> None:
        """Cancel only the pending ticket; keep existing paired identities."""
        with self._lock:
            self._pending_hash = ""
            self._pending_ticket = ""
            self._pending_expires_at = 0.0
            self._pending_attempts_left = 0

    def record_helper_version(self, client_id: str, client_secret: str, version: str) -> bool:
        """Persist only a version from an already authenticated paired client.

        A hello for an unconsumed pairing ticket cannot create a client or
        consume that ticket. Repeated heartbeats do not rewrite the file.
        """
        if not helper_capabilities(version) or not self.credentials_valid(client_id, client_secret):
            return False
        with self._lock:
            state = self._load()
            client = state["clients"].get(client_id)
            if not isinstance(client, dict) or not hmac.compare_digest(
                str(client.get("secretHash") or ""), secret_hash(client_secret)
            ):
                return False
            if client.get("helperVersion") != version:
                client["helperVersion"] = version
                self._save(state)
            return True

    def helper_version_for_key(self, client_key: str) -> str:
        """Find version for the bound client, never another profile's heartbeat."""
        if not isinstance(client_key, str) or not re.fullmatch(r"[0-9a-f]{64}", client_key):
            return ""
        with self._lock:
            for client_id, client in self._load()["clients"].items():
                if (CLIENT_ID_RE.fullmatch(client_id) and isinstance(client, dict)
                        and hmac.compare_digest(secret_hash(client_id), client_key)):
                    version = client.get("helperVersion", "")
                    return version if helper_capabilities(version) else ""
        return ""

    def bind_account(self, client_id: str, account_subject: str) -> bool:
        client_id = str(client_id or "").lower()
        account_subject = str(account_subject or "").strip()
        if not CLIENT_ID_RE.fullmatch(client_id) or not account_subject:
            return False
        with self._lock:
            state = self._load()
            client = state["clients"].get(client_id)
            if not isinstance(client, dict):
                return False
            current = str(client.get("accountSubject") or "")
            if current and current != account_subject:
                return False
            if not current:
                client["accountSubject"] = account_subject
                self._save(state)
            return True

    def account_matches(self, client_id: str, account_subject: str) -> bool:
        client_id = str(client_id or "").lower()
        account_subject = str(account_subject or "").strip()
        if not account_subject:
            return False
        with self._lock:
            client = self._load()["clients"].get(client_id)
            if not isinstance(client, dict):
                return False
            bound = str(client.get("accountSubject") or "")
            return bool(bound and hmac.compare_digest(bound, account_subject))

    def account_matches_key(self, client_key: str, account_subject: str) -> bool:
        """Read-only exact ownership proof; empty/unbound identities never pass."""
        if (not isinstance(client_key, str) or not re.fullmatch(r"[0-9a-f]{64}", client_key)
                or not isinstance(account_subject, str) or not account_subject):
            return False
        with self._lock:
            for client_id, client in self._load()["clients"].items():
                if (CLIENT_ID_RE.fullmatch(client_id) and isinstance(client, dict)
                        and hmac.compare_digest(secret_hash(client_id), client_key)):
                    bound = client.get("accountSubject")
                    return bool(isinstance(bound, str) and bound
                                and hmac.compare_digest(bound, account_subject))
        return False

    def has_clients(self) -> bool:
        """只读：本机是否保存过任何浏览器配对（不返回身份，只供界面引导）。"""
        with self._lock:
            return any(CLIENT_ID_RE.fullmatch(str(client_id)) and isinstance(client, dict)
                       for client_id, client in self._load()["clients"].items())

    def revoke_all(self) -> None:
        with self._lock:
            self._pending_hash = ""
            self._pending_ticket = ""
            self._pending_expires_at = 0.0
            self._pending_attempts_left = 0
            try:
                self.state_file.unlink()
            except FileNotFoundError:
                pass


__all__ = [
    "BrowserBridgeManager",
    "PAIR_TTL_SECONDS",
    "load_or_create_secret",
    "secret_hash",
    "write_private_json",
]
