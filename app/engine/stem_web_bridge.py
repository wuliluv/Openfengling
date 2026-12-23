"""Account/profile-bound coordination for the local official-page stem trial.

The native task journal owns the one-shot paid-submit fence. This bridge only
delivers a bounded command to the already paired browser profile and accepts a
small fixed progress vocabulary; it never accepts result IDs, URLs, page data,
credentials or CAPTCHA material from a webpage.
"""
import math
import re
import secrets
import threading
import time

from stem_jobs import JobError
from stem_separation import UUID_RE

CAPABILITY = "stem-web-handoff-v1"
SINGLE_SUBMIT_CAPABILITY = "stem-web-single-submit-v1"
TTL = 15 * 60
CAPABILITY_TTL = 75
DELIVERY_INTERVAL = 8
DELIVERY_ATTEMPTS = 3
FIRST_DELIVERY_WAIT = 45
OPENED_SUBMISSION_WAIT = 75
# Windows (store helper 0.7.8 runs its paid automation once per command, with
# fixed waits): web_app first sends the unpaid open-song for the same song and
# holds this one paid offer until the helper acknowledged it AND the paired
# profile synced a long enough login again (the page is signed in), plus a
# short settle. Caps keep it bounded; after a cap the offer is delivered as
# before. The hold only times the first delivery; it never adds a second paid
# offer.
WARMUP_SETTLE = 3
# Helper 0.7.8 force-syncs a page's login every 30 s; let that land first.
WARMUP_AFTER_OPEN = 35
WARMUP_TOTAL = 40
# Helper 0.7.8 silently drops an offer unless the receiving page's own last
# synced login still has 30 s left (content.js sessionClaims minTtl). A sync
# releases the hold only if its token outlives the release by that, one
# redelivery interval and a margin; a later shorter sync withdraws it again.
WARMUP_PAGE_TTL = 30
WARMUP_TTL_MARGIN = 2
# Until then the opened page is asked (unpaid refresh-login, which makes it
# fetch a fresh login) at most this often.
WARMUP_REFRESH_INTERVAL = 3


class StemWebBridge:
    def __init__(self, *, clock=time.time, require_single_submit=False):
        self.clock = clock
        self.require_single_submit = require_single_submit
        self.lock = threading.RLock()
        self.capabilities = {}
        self.commands = {}

    @staticmethod
    def _key(target, account):
        if (not isinstance(target, str) or not re.fullmatch(r"[a-f0-9]{64}", target)
                or not isinstance(account, str) or not 0 < len(account) <= 256):
            raise JobError("WEB_BROWSER_REQUIRED", "请在此本地测试版中连接对应浏览器和 Suno 账号。")
        return target, account

    def _prune(self):
        now = self.clock()
        self.capabilities = {k: v for k, v in self.capabilities.items() if now - v[0] <= CAPABILITY_TTL}
        # Keep one bounded expired status for each recent task. No credentials,
        # CAPTCHA data, page content or remote result URLs live in this map.
        self.commands = {k: v for k, v in self.commands.items() if now - v["expiresAt"] <= TTL}

    def observe(self, target, account, version_supported, capabilities):
        key = self._key(target, account)
        with self.lock:
            self._prune()
            if (version_supported and isinstance(capabilities, list)
                    and len(capabilities) <= 8 and CAPABILITY in capabilities):
                if len(self.capabilities) < 16 or key in self.capabilities:
                    self.capabilities[key] = (self.clock(), SINGLE_SUBMIT_CAPABILITY in capabilities)
            else:
                self.capabilities.pop(key, None)

    def available(self, target, account):
        try:
            key = self._key(target, account)
        except JobError:
            return False
        with self.lock:
            self._prune()
            return key in self.capabilities

    def require_available(self, target, account):
        if not self.available(target, account):
            raise JobError("WEB_HELPER_REQUIRED", "网页分轨协作需要登录助手 0.7.5 或更高版本。请在 Chrome 商店更新登录助手后重新连接，并保持 Suno 页面打开；更新助手不需要重装风聆Studio。")

    def can_auto_submit(self, target, account):
        try:
            key = self._key(target, account)
        except JobError:
            return False
        with self.lock:
            self._prune()
            offer = self.capabilities.get(key)
            return bool(offer and (not self.require_single_submit or offer[1]))

    def queue(self, prepared, target, account, *, reopen=False, warmup_song=None):
        key = self._key(target, account)
        task = prepared.get("taskId")
        source = prepared.get("songId")
        mode = prepared.get("mode")
        if (not isinstance(task, str) or not re.fullmatch(r"[a-f0-9]{16}", task)
                or not isinstance(source, str) or not UUID_RE.fullmatch(source)
                or mode not in {"lead_vocal", "auto_split"}):
            raise JobError("WEB_HANDOFF_INVALID", "歌曲交接信息不完整；未通知官网提交。")
        with self.lock:
            self.require_available(target, account)
            index = (key, task)
            old = self.commands.get(index)
            if old and self.clock() < old["expiresAt"]:
                if old["sourceId"] != source or old["mode"] != mode:
                    raise JobError("WEB_HANDOFF_CONFLICT", "原网页分轨仍待核对，请先取回原任务结果。")
                if not reopen:
                    return self._status(old)
            if len(self.commands) >= 16 and index not in self.commands:
                raise JobError("WEB_HANDOFF_BUSY", "网页交接较多，请稍后再试；原任务已保留。")
            automation = prepared.get("webAutomation", "manual")
            submit_nonce = prepared.get("submitNonce", "")
            if automation not in {"manual", "submit", "monitor"}:
                raise JobError("WEB_HANDOFF_INVALID", "官网自动分轨状态无效；未通知网页操作。")
            if automation in {"submit", "monitor"} and not re.fullmatch(r"[a-f0-9]{32}", str(submit_nonce)):
                raise JobError("WEB_HANDOFF_INVALID", "官网自动分轨授权无效；未通知网页操作。")
            now = self.clock()
            if self.require_single_submit:
                # The app has explicitly switched to this durable task. Retire
                # other commands for the same account before offering the new one.
                for (owner, other_task), saved in self.commands.items():
                    if owner == key and other_task != task:
                        saved["expiresAt"] = min(saved["expiresAt"], now)
            self.commands[index] = {
                "commandId": secrets.token_hex(16), "handoffId": secrets.token_hex(16),
                "kind": "open-stems", "sourceId": source, "mode": mode,
                "url": "https://suno.com/song/" + source,
                "automation": automation, "submitNonce": submit_nonce,
                "expiresAt": int(now) + TTL,
                "state": "queued", "deliveryAttempts": 0, "nextDeliveryAt": now, "checkSequence": 0,
            }
            if (self.require_single_submit and not reopen and automation == "submit"
                    and isinstance(warmup_song, str) and re.fullmatch(r"[a-f0-9]{32}", warmup_song)):
                # nextDeliveryAt is the release time while undelivered, so
                # FIRST_DELIVERY_WAIT still counts from when it became deliverable.
                self.commands[index]["warmup"] = {"song": warmup_song, "openedAt": None, "loginAt": None,
                                                  "capAt": now + WARMUP_TOTAL, "refreshedAt": None}
                self.commands[index]["nextDeliveryAt"] = now + WARMUP_TOTAL
            return self._status(self.commands[index])

    def _held(self, command, now):
        return bool(command.get("warmup") and command["state"] == "queued" and not command["deliveryAttempts"]
                    and now < command["expiresAt"])

    def _warmup_opened(self, target, song):
        """The paired page acknowledged the unpaid open-song. Delivery timing only."""
        with self.lock:
            now, changed = self.clock(), False
            for (owner, _task), command in self.commands.items():
                hold = command.get("warmup")
                if (owner[0] == target and self._held(command, now) and hold["openedAt"] is None
                        and hold["song"] == song):
                    hold["openedAt"] = now
                    hold["capAt"] = min(hold["capAt"], now + WARMUP_AFTER_OPEN)
                    command["nextDeliveryAt"] = hold["capAt"]
                    changed = True
            return changed

    def _warmup_login_synced(self, target, account, expires_at):
        """The paired profile synced its login (token expiry `expires_at`) after that acknowledgement.

        The helper keeps the token it just synced as the page's own login and
        refuses the offer once that has under WARMUP_PAGE_TTL left. Only a
        long enough token releases the hold; every later sync is judged again.
        """
        try:
            key = self._key(target, account)
        except JobError:
            return False
        if (isinstance(expires_at, bool) or not isinstance(expires_at, (int, float))
                or not math.isfinite(expires_at)):
            expires_at = 0.0
        with self.lock:
            now, changed = self.clock(), False
            for (owner, _task), command in self.commands.items():
                hold = command.get("warmup")
                if owner == key and self._held(command, now) and hold["openedAt"] is not None:
                    release = min(hold["capAt"], now + WARMUP_SETTLE)
                    if expires_at - release >= WARMUP_PAGE_TTL + DELIVERY_INTERVAL + WARMUP_TTL_MARGIN:
                        hold["loginAt"] = now
                        command["nextDeliveryAt"] = release
                    else:
                        hold["loginAt"] = None
                        command["nextDeliveryAt"] = hold["capAt"]
                    changed = True
            return changed

    def _warmup_refresh_due(self, target, account):
        """Ask the opened page for a fresh login now? Unpaid; spaced; only while still held."""
        try:
            key = self._key(target, account)
        except JobError:
            return False
        with self.lock:
            now = self.clock()
            for (owner, _task), command in self.commands.items():
                hold = command.get("warmup")
                if (owner == key and self._held(command, now) and hold["openedAt"] is not None
                        and hold["loginAt"] is None and now < command["nextDeliveryAt"]
                        and (hold["refreshedAt"] is None or now >= hold["refreshedAt"] + WARMUP_REFRESH_INTERVAL)):
                    hold["refreshedAt"] = now
                    return True
            return False

    def _warmup_wait(self, target, account):
        """Seconds until a held offer for this profile, or its login refresh, is due, else None."""
        try:
            key = self._key(target, account)
        except JobError:
            return None
        with self.lock:
            now = self.clock()
            waits = []
            for (owner, _task), command in self.commands.items():
                if owner != key or not self._held(command, now):
                    continue
                hold = command["warmup"]
                waits.append(command["nextDeliveryAt"] - now)
                if hold["openedAt"] is not None and hold["loginAt"] is None and hold["refreshedAt"] is not None:
                    waits.append(hold["refreshedAt"] + WARMUP_REFRESH_INTERVAL - now)
            # Wake for the next future event; something already due was handled by the caller.
            future = [wait for wait in waits if wait > 0]
            return min(future) if future else (0.0 if waits else None)

    def next_action(self, target, account, capabilities):
        key = self._key(target, account)
        if not isinstance(capabilities, list) or CAPABILITY not in capabilities:
            return {}
        with self.lock:
            self._prune()
            if key not in self.capabilities:
                return {}
            now = self.clock()
            single_submit = SINGLE_SUBMIT_CAPABILITY in capabilities
            for (owner, _task), command in self.commands.items():
                if (owner == key and command["state"] == "queued"
                        and (command["automation"] != "submit" or not self.require_single_submit or single_submit)
                        and command["deliveryAttempts"] < DELIVERY_ATTEMPTS
                        and command["nextDeliveryAt"] <= now < command["expiresAt"]):
                    # Retry only the local offer with the same identifiers. The
                    # durable journal still authorizes at most one Extract click.
                    command["deliveryAttempts"] += 1
                    command["nextDeliveryAt"] = now + DELIVERY_INTERVAL
                    action = {k: command[k] for k in ("commandId", "handoffId", "kind", "sourceId", "mode", "url",
                                                     "automation", "submitNonce", "expiresAt")}
                    if self.require_single_submit and single_submit:
                        action["replaceStaleTask"] = True
                    return action
        return {}

    def _event_details(self, target, account, event):
        """Advance bridge state only. Writes no journal; private on purpose."""
        key = self._key(target, account)
        if (not isinstance(event, dict) or set(event) != {"commandId", "handoffId", "kind"}
                or event.get("kind") not in {"opened", "submit-starting", "verification-required",
                                             "submitted", "submit-failed", "check-results"}):
            return None
        with self.lock:
            self._prune()
            for (owner, task), command in self.commands.items():
                if (owner != key or not command["deliveryAttempts"] or self.clock() >= command["expiresAt"]
                        or event.get("commandId") != command["commandId"]
                        or event.get("handoffId") != command["handoffId"]):
                    continue
                if event["kind"] == "opened":
                    if command["state"] == "queued":
                        command["state"] = "opened"
                        command["openedAt"] = self.clock()
                    return {"taskId": task, "kind": event["kind"]}
                if command["automation"] not in {"submit", "monitor"}:
                    if event["kind"] != "check-results" or command["state"] not in {"opened", "check_requested"}:
                        return None
                elif event["kind"] == "submit-starting":
                    if command["automation"] != "submit" or command["state"] != "opened":
                        return None
                    command["state"] = "submit_starting"
                    return {"taskId": task, "kind": event["kind"]}
                elif event["kind"] == "verification-required":
                    if command["state"] not in {"submit_starting", "verification_required"}:
                        return None
                    command["state"] = "verification_required"
                    return {"taskId": task, "kind": event["kind"]}
                elif event["kind"] == "submitted":
                    if command["state"] not in {"submit_starting", "verification_required", "submitted", "check_requested"}:
                        return None
                    command["state"] = "submitted"
                    command.setdefault("submittedAt", int(self.clock()))
                    return {"taskId": task, "kind": event["kind"]}
                elif event["kind"] == "submit-failed":
                    if command["state"] not in {"submit_starting", "verification_required", "submit_failed"}:
                        return None
                    command["state"] = "submit_failed"
                    return {"taskId": task, "kind": event["kind"]}
                if command["state"] not in {"opened", "submit_starting", "submitted", "verification_required", "check_requested"}:
                    return None
                # Result checks are read-only and rate-limited by the helper.
                sequence = (1 if command["automation"] == "manual"
                            else min(command["checkSequence"] + 1, 1000000))
                # A slow acknowledgement is not a failed submission. Permit
                # read-only reconciliation while retaining its uncertain /
                # verification state and, importantly, its one-shot fence.
                command["checkSequence"] = sequence
                if command["state"] not in {"submit_starting", "verification_required"}:
                    command["state"] = "check_requested"
                return {"taskId": task, "kind": event["kind"]}
        return None

    def _event_for_tests(self, target, account, event):
        """Apply an event WITHOUT the journal handshake. Tests only.

        This is the bypass, not the product path: it mutates bridge state
        directly and writes no task journal entry, so it cannot honour the
        guarantee that bridge progress is published only after the journal
        accepted the event -- and with it the one-shot paid-submit fence.
        Product code must call accept_event() instead.
        """
        return self._event_details(target, account, event) is not None

    def accept_event(self, target, account, event, persist_submission, *, capabilities=None):
        """Publish bridge progress only after the journal accepts the event.

        The callback must perform local journal work only. Lock order is bridge
        -> collection -> job; no collection/job operation calls back here.
        """
        with self.lock:
            if (self.require_single_submit and isinstance(event, dict) and event.get("kind") == "submit-starting"
                    and (not isinstance(capabilities, list) or SINGLE_SUBMIT_CAPABILITY not in capabilities)):
                return False
            before = {key: dict(command) for key, command in self.commands.items()}
            details = self._event_details(target, account, event)
            if details is None:
                return False
            if details["kind"] in {"submit-starting", "verification-required", "submitted", "submit-failed"}:
                try:
                    persist_submission(details["taskId"], details["kind"])
                except Exception:
                    self.commands = before
                    # The snapshot was taken before _event_details' own _prune(),
                    # so restoring it can bring back commands already past the
                    # retention window. Re-apply that window at once: a rollback
                    # must restore state, never retired slots.
                    self._prune()
                    return False
            return True

    def _status(self, command):
        now = self.clock()
        state = command["state"]
        if now >= command["expiresAt"]:
            state = "expired"
        elif state == "queued":
            attempts = command["deliveryAttempts"]
            if ((attempts >= DELIVERY_ATTEMPTS and now >= command["nextDeliveryAt"])
                    or (attempts == 0 and now >= command["nextDeliveryAt"] + FIRST_DELIVERY_WAIT)):
                state = "delivery_unconfirmed"
        elif (state == "opened" and command["automation"] == "submit"
              and now >= command["openedAt"] + OPENED_SUBMISSION_WAIT):
            state = "submission_not_started"
        result = {"state": state, "checkSequence": command["checkSequence"],
                  "generation": command["commandId"]}
        if state == "queued" and self._held(command, now) and now < command["nextDeliveryAt"]:
            result["warmup"] = True
        if type(command.get("submittedAt")) is int:
            result["submittedAt"] = command["submittedAt"]
        return result

    def status(self, task, target, account):
        try:
            key = self._key(target, account)
        except JobError:
            return {"state": "none", "checkSequence": 0}
        with self.lock:
            self._prune()
            command = self.commands.get((key, task))
            return self._status(command) if command else {"state": "none", "checkSequence": 0}

    def complete(self, task, target, account):
        with self.lock:
            self.commands.pop((self._key(target, account), task), None)
