"use strict";

const SUNO_MATCHES = ["https://suno.com/*", "https://www.suno.com/*"];
const UPDATE_SESSION_KEY = "fenglingPendingHelperUpdate";
const RESUME_LOCAL_KEY = "fenglingInstallResumeReceipts";
let activeLocalRequests = 0;
let pendingUpdateVersion = "";
let reloadStarted = false;
let updateCheck = null;
let installResumeJob = null;
let activeStateOperations = 0;
// 本地原型：协作上下文只活在 Worker 内存，绝不落网页、URL 或持久存储。
// Worker 重启即失效，风聆里的原任务仍保留；助手不会据此重新生成。
const stemContexts = new Map();
const STEM_CAPABILITY = "stem-web-handoff-v1";
const STEM_CONTEXT_TTL_SECONDS = 30 * 60;

function validStemAction(value, now = Date.now() / 1000) {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const { kind, commandId, handoffId, sourceId, mode, url, automation, submitNonce, expiresAt, replaceStaleTask } = value;
  if (kind !== "open-stems" || typeof commandId !== "string" || !/^[a-f0-9]{32}$/.test(commandId)
      || typeof handoffId !== "string" || !/^[a-f0-9]{32}$/.test(handoffId)
      || typeof sourceId !== "string" || !/^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/.test(sourceId)
      || !["lead_vocal", "auto_split"].includes(mode)
      || url !== `https://suno.com/song/${sourceId}`
      || !["manual", "submit", "monitor"].includes(automation)
      || (automation !== "manual" && (typeof submitNonce !== "string" || !/^[a-f0-9]{32}$/.test(submitNonce)))
      || (automation === "manual" && submitNonce !== "")
      || (replaceStaleTask !== undefined && replaceStaleTask !== true)
      || !Number.isInteger(expiresAt) || expiresAt <= now
      || expiresAt > now + STEM_CONTEXT_TTL_SECONDS) return null;
  return { kind, commandId, handoffId, sourceId, mode, url, automation, submitNonce, expiresAt,
    ...(replaceStaleTask === true ? { replaceStaleTask: true } : {}) };
}

function pruneStemContexts() {
  for (const [tabId, context] of stemContexts) {
    if (!validStemAction(context.action)) stemContexts.delete(tabId);
  }
}

function clearStemContextsForPort(port) {
  for (const [tabId, context] of stemContexts) {
    if (context.bridge.port === port) stemContexts.delete(tabId);
  }
}

function sameStemBridge(actual, expected) {
  return !!(actual && expected && actual.port === expected.port
    && actual.clientId === expected.clientId && actual.clientSecret === expected.clientSecret);
}

async function currentStemBridge(bridge, sender) {
  if (!bridge || !validBridgePort(bridge.port)) return false;
  const tabKey = bridgeTabKey(sender.tab.id);
  const [local, session] = await Promise.all([
    chrome.storage.local.get(["fenglingBridgeProfiles"]), chrome.storage.session.get([tabKey])
  ]);
  const profile = record(local.fenglingBridgeProfiles)[String(bridge.port)];
  return !!(profile && profile.paired && session[tabKey] === bridge.port
    && profile.clientId === bridge.clientId && profile.clientSecret === bridge.clientSecret);
}

async function recordStemOffer(message, sender, response) {
  const action = validStemAction(response && response.payload && response.payload.action);
  if (!action || !response.ok || response.payload.ok !== true
      || !Array.isArray(message.body.helperCapabilities)
      || !message.body.helperCapabilities.includes(STEM_CAPABILITY)) return;
  const bridge = { port: message.port, clientId: message.body.clientId, clientSecret: message.body.clientSecret };
  await queueBridgeState(async () => {
    pruneStemContexts();
    if (!await currentStemBridge(bridge, sender)) return;
    for (const [tabId, context] of stemContexts) {
      if (context.action.commandId === action.commandId) {
        // 同一长轮询命令即使被多页看见，也只归最先领取的那一页。
        if (tabId !== sender.tab.id || !sameStemBridge(context.bridge, bridge)) return;
        return;
      }
    }
    const previous = stemContexts.get(sender.tab.id);
    if (previous && !previous.checkRequested) {
      const sameBridge = sameStemBridge(previous.bridge, bridge);
      const sameSong = previous.action.sourceId === action.sourceId && previous.action.mode === action.mode;
      // A paired desktop can explicitly retire a task that never reached the
      // paid click. Keep an unresolved in-flight paid attempt on its own tab.
      const paidAttempt = previous.action.automation === "submit" && previous.submitLocked;
      if (!sameBridge || (!sameSong && !(action.replaceStaleTask && !paidAttempt))) return;
    }
    if (stemContexts.size >= 32 && !stemContexts.has(sender.tab.id)) return;
    // App 明确重新交接会轮换 command/handoff，原歌曲 fence 不变。
    // 只替换同一配对、歌曲和模式；新的领取页可能是另一个 Suno 标签，
    // 因此把这一协作所有旧标签的上下文一起作废，迟到 ACK 不得复活。
    for (const [tabId, saved] of stemContexts) {
      if (sameStemBridge(saved.bridge, bridge) && saved.action.sourceId === action.sourceId
          && saved.action.mode === action.mode) stemContexts.delete(tabId);
    }
    stemContexts.set(sender.tab.id, { action, bridge, accountId: "", opened: false,
      opening: false, checkRequested: false, submitLocked: action.automation !== "submit",
      lastCheckAt: 0 });
  });
}

async function stemContextOperation(message, sender) {
  pruneStemContexts();
  if (message.action === "account") {
    if (typeof message.accountId !== "string" || !message.accountId || message.accountId.length > 256
        || !await currentStemBridge(message.bridge, sender)) return { ok: false };
    for (const [tabId, saved] of stemContexts) {
      if (saved.bridge.port === message.bridge.port && saved.accountId && saved.accountId !== message.accountId) {
        stemContexts.delete(tabId);
      }
    }
    return { ok: true };
  }
  const context = stemContexts.get(sender.tab.id);
  if (!context) return { ok: false, reason: "stem-context-ended" };
  if (message.action === "peek") return { ok: true };
  if (message.action === "clear") {
    if (message.commandId !== context.action.commandId || message.handoffId !== context.action.handoffId) {
      return { ok: false, reason: "stem-command-mismatch" };
    }
    stemContexts.delete(sender.tab.id);
    return { ok: true };
  }
  if (!["arm", "read"].includes(message.action) || JSON.stringify(message).length > 4096
      || !sameStemBridge(context.bridge, message.bridge)
      || !await currentStemBridge(context.bridge, sender)) {
    stemContexts.delete(sender.tab.id);
    return { ok: false, reason: "stem-pairing-changed" };
  }
  const accountId = message.accountId;
  if (typeof accountId !== "string" || !accountId || accountId.length > 256) {
    return { ok: false, reason: "stem-account-unavailable" };
  }
  if (message.action === "arm") {
    if (message.commandId !== context.action.commandId || message.handoffId !== context.action.handoffId) {
      return { ok: false, reason: "stem-command-mismatch" };
    }
    if (!context.accountId) context.accountId = accountId;
  }
  if (context.accountId !== accountId) {
    stemContexts.delete(sender.tab.id);
    return { ok: false, reason: "stem-account-changed" };
  }
  return { ok: true, action: { ...context.action }, opened: context.opened,
    checkRequested: context.checkRequested, submitLocked: context.submitLocked };
}

async function postStemEvent(message, sender) {
  const event = message.body.stemEvent;
  const selected = await queueBridgeState(async () => {
    pruneStemContexts();
    const context = stemContexts.get(sender.tab.id);
    const bridge = { port: message.port, clientId: message.body.clientId, clientSecret: message.body.clientSecret };
    if (!event || Object.keys(event).sort().join(",") !== "commandId,handoffId,kind"
        || !context || !context.accountId || !sameStemBridge(context.bridge, bridge)
        || !await currentStemBridge(context.bridge, sender)
        || event.commandId !== context.action.commandId || event.handoffId !== context.action.handoffId
        || !["opened", "submit-starting", "verification-required", "submitted",
              "submit-failed", "check-results"].includes(event.kind)) return null;
    if (event.kind === "opened") {
      if (context.opening || context.opened) return null;
      context.opening = true;
    } else if (event.kind === "submit-starting") {
      if (!context.opened || context.action.automation !== "submit" || context.submitLocked) return null;
      // 必须先在 Worker 和本机账本同时锁定，网页才允许点一次 Extract。
      context.submitLocked = true;
    } else if (["verification-required", "submitted", "submit-failed"].includes(event.kind)) {
      if (!context.opened || !context.submitLocked || context.action.automation === "manual") return null;
    } else {
      const now = Date.now();
      if (!context.opened || (context.lastCheckAt && now - context.lastCheckAt < 8000)) return null;
      context.lastCheckAt = now;
      context.checkRequested = true;
    }
    return context;
  });
  if (!selected) return { ok: false, status: 0, payload: { reason: "stem-context-ended-or-used" } };
  const response = await postToLocalApp(message);
  const stillCurrent = await queueBridgeState(() => {
    if (stemContexts.get(sender.tab.id) !== selected) return false;
    if (event.kind === "opened") {
      selected.opening = false;
      if (response.ok && response.payload.ok === true) selected.opened = true;
      else stemContexts.delete(sender.tab.id);
    } else if (event.kind === "submit-starting" && !(response.ok && response.payload.ok === true)) {
      // 本机持久锁失败时仍保持 submitLocked=true，失败关闭，绝不在网页重试扣费动作。
      selected.submitLocked = true;
    }
    return true;
  });
  return stillCurrent ? response : { ok: false, status: 0, payload: { reason: "stem-context-ended-or-used" } };
}

// 没有 scripting 权限时，reload 会使旧页的脚本失效，无法无刷新接续。
// 因此只在所有 Suno 页都已关闭且请求结束后应用更新，不刷新/关闭客户页面。
async function applyPendingUpdateWhenSafe() {
  if (!pendingUpdateVersion || reloadStarted || activeLocalRequests || activeStateOperations || installResumeJob) return;
  if (updateCheck) return updateCheck;
  updateCheck = (async () => {
    try {
      const tabs = await chrome.tabs.query({ url: SUNO_MATCHES });
      if (tabs.length || activeLocalRequests || activeStateOperations || installResumeJob || reloadStarted) return;
      reloadStarted = true;
      chrome.runtime.reload();
    } catch (_) {
      reloadStarted = false;
    }
  })().finally(() => { updateCheck = null; });
  return updateCheck;
}

function noteAvailableUpdate(details) {
  const version = String((details && details.version) || "");
  if (!/^\d+(?:\.\d+){1,3}$/.test(version)) return;
  pendingUpdateVersion = version;
  // session 不落盘、不向内容脚本开放；Worker 暂停后仍保留更新提醒。
  Promise.resolve(chrome.storage.session.set({ [UPDATE_SESSION_KEY]: version }))
    .catch(() => {}).then(() => applyPendingUpdateWhenSafe());
}

function installPairCandidate(tab) {
  if (!tab || tab.incognito || !Number.isInteger(tab.id) || !Number.isInteger(tab.windowId)) return null;
  try {
    const url = new URL(String(tab.url || ""));
    if (url.protocol !== "https:" || !["suno.com", "www.suno.com"].includes(url.hostname)
        || url.port || url.username || url.password || url.pathname !== "/" || url.search) return null;
    const params = new URLSearchParams(url.hash.slice(1));
    if (Array.from(params.keys()).length !== 1 || !params.has("fengling-connect")) return null;
    const ticket = String(params.get("fengling-connect") || "").toUpperCase();
    const match = /^(\d{4,5})-([A-HJ-NP-Z2-9]{8})$/.exec(ticket);
    const port = match ? Number(match[1]) : 0;
    if (port < 1024 || port > 65535) return null;
    return { tabId: tab.id, windowId: tab.windowId, url: url.href, ticket, port };
  } catch (_) { return null; }
}

async function pendingInstallCandidate() {
  const tabs = await chrome.tabs.query({ url: SUNO_MATCHES });
  const candidates = tabs.map(installPairCandidate).filter(Boolean);
  // 不从多个不同的连接请求中猜测客户要连接哪一份软件。
  if (new Set(candidates.map(item => item.ticket)).size !== 1) return null;
  return candidates[0] || null;
}

function randomIdentityHex(bytes) {
  return Array.from(crypto.getRandomValues(new Uint8Array(bytes)),
    value => value.toString(16).padStart(2, "0")).join("");
}

async function resumeInstallPairing() {
  if (installResumeJob) return installResumeJob;
  installResumeJob = (async () => {
    try {
      // 仅本次安装/升级可接续 App 已明确发起且仍有效的连接；不扫描凭据。
      const candidate = await pendingInstallCandidate();
      if (!candidate || !chrome.storage.local) return;
      const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(candidate.ticket));
      const key = Array.from(new Uint8Array(digest), value => value.toString(16).padStart(2, "0")).join("");
      // session 会随扩展 reload/update 清空；去重哈希必须保留在不参与同步的
      // local 中，才能跨这两种安装事件避免把同一有效票据反复打开。
      const state = await chrome.storage.local.get([RESUME_LOCAL_KEY]);
      const loadedAt = Date.now();
      const receipts = Object.fromEntries(Object.entries(state[RESUME_LOCAL_KEY] || {})
        .filter(([digest, timestamp]) => /^[a-f0-9]{64}$/.test(digest)
          && Number.isFinite(timestamp) && timestamp > loadedAt - 24 * 60 * 60 * 1000
          && timestamp <= loadedAt)
        .sort((a, b) => a[1] - b[1]).slice(-32));
      if (Object.prototype.hasOwnProperty.call(receipts, key)) return;
      const version = String(chrome.runtime.getManifest().version || "");
      const response = await postToLocalApp({ port: candidate.port, path: "/api/login/helper/hello",
        body: { extensionVersion: version, extensionInstanceId: chrome.runtime.id,
          browserFamily: /\bEdg\//.test(String(navigator.userAgent || "")) ? "edge" : "chrome",
          // 仅 observe 校验格式所需的一次性随机身份，不读/写已配对账号身份。
          clientId: randomIdentityHex(16), clientSecret: randomIdentityHex(32), pairTicket: candidate.ticket },
        timeoutMs: 1800 });
      if (!response.ok || response.payload.ok !== true) return;
      // hello 在本机验证了当前票据及5分钟有效期，并未消耗票据；再核对页面
      // 没有被客户切走/替换，也没有出现第二个连接请求。
      const current = await pendingInstallCandidate();
      if (!current || current.ticket !== candidate.ticket || current.url !== candidate.url
          || current.tabId !== candidate.tabId || current.windowId !== candidate.windowId) return;
      const now = Date.now();
      const nextReceipts = Object.fromEntries(Object.entries(receipts)
        .filter(([, timestamp]) => Number(timestamp) > now - 24 * 60 * 60 * 1000).slice(-31));
      nextReceipts[key] = now;
      // 先记收据，再创建：创建结果不明也不重开、不重复提交。收据只有哈希。
      await chrome.storage.local.set({ [RESUME_LOCAL_KEY]: nextReceipts });
      // 写收据也会让出执行权：期间客户可能已切页或发起另一条连接。
      const finalCandidate = await pendingInstallCandidate();
      if (!finalCandidate || finalCandidate.ticket !== candidate.ticket || finalCandidate.url !== candidate.url
          || finalCandidate.tabId !== candidate.tabId || finalCandidate.windowId !== candidate.windowId) return;
      await chrome.tabs.create({ windowId: candidate.windowId, url: candidate.url, active: true });
    } catch (_) {
      // 无有效票据、旧客户端/存储不可用或创建失败时，由 App 提示重新连接。
    }
  })().finally(() => {
    installResumeJob = null;
    void applyPendingUpdateWhenSafe();
  });
  return installResumeJob;
}

if (chrome.runtime.onUpdateAvailable) chrome.runtime.onUpdateAvailable.addListener(noteAvailableUpdate);
if (chrome.runtime.onInstalled) chrome.runtime.onInstalled.addListener((details) => {
  if (!details || !["install", "update"].includes(details.reason)) return;
  pendingUpdateVersion = "";
  Promise.resolve(chrome.storage.session.remove([UPDATE_SESSION_KEY])).catch(() => {});
  void resumeInstallPairing();
});
if (chrome.tabs && chrome.tabs.onRemoved) chrome.tabs.onRemoved.addListener((tabId) => {
  stemContexts.delete(tabId);
  if (Number.isInteger(tabId) && chrome.storage && chrome.storage.session) {
    void queueBridgeState(() => chrome.storage.session.remove([bridgeTabKey(tabId)])).catch(() => {});
  }
  void applyPendingUpdateWhenSafe();
});
if (chrome.tabs && chrome.tabs.onUpdated) chrome.tabs.onUpdated.addListener(() => {
  void applyPendingUpdateWhenSafe();
});
if (chrome.storage && chrome.storage.session) {
  chrome.storage.session.get([UPDATE_SESSION_KEY]).then((state) => {
    const version = String(state[UPDATE_SESSION_KEY] || "");
    if (version && version !== String(chrome.runtime.getManifest().version || "") && !pendingUpdateVersion) {
      pendingUpdateVersion = version;
      void applyPendingUpdateWhenSafe();
    }
  }).catch(() => {});
}

const LOCAL_POST_PATHS = new Set([
  "/api/login/helper/hello",
  "/api/login/helper/action",
  "/api/login/helper/status",
  "/suno-token"
]);

function validSunoSender(sender) {
  const pageUrl = String((sender && (sender.url || (sender.tab && sender.tab.url))) || "");
  return /^https:\/\/(?:www\.)?suno\.com\//.test(pageUrl);
}

// 所有标签页的身份/待配对状态只有 Worker 能写。读-判断-写必须共用一条
// 队列：即使端口不同，仍在写同一 profiles map，不能用各端口独立的锁。
// 网络请求不占用这条队列，失败也不能使后续状态操作永远排队。
let bridgeStateTail = Promise.resolve();
function queueBridgeState(operation) {
  activeStateOperations += 1;
  const result = bridgeStateTail.then(operation).finally(() => {
    activeStateOperations -= 1;
    void applyPendingUpdateWhenSafe();
  });
  bridgeStateTail = result.catch(() => {});
  return result;
}
const bridgeTabKey = tabId => `fenglingBridgeTabPort:${tabId}`;
const validBridgePort = value => Number.isInteger(value) && value >= 1024 && value <= 65535;
const record = value => value && typeof value === "object" && !Array.isArray(value) ? value : {};
function parsedBridgeTicket(value) {
  if (typeof value !== "string" || value.length > 32) return null;
  const match = /^(\d{4,5})-([A-HJ-NP-Z2-9]{8})$/.exec(value);
  return match && validBridgePort(Number(match[1])) ? { ticket: value, port: Number(match[1]) } : null;
}
function validPendingPair(value, now) {
  const parsed = parsedBridgeTicket(value && value.ticket);
  return !!(parsed && parsed.port === value.port && /^[a-f0-9]{32}$/.test(value.generation)
    && Number.isFinite(value.expiresAt) && value.expiresAt > now
    && value.expiresAt <= now + 5 * 60 * 1000);
}
function samePendingPair(actual, expected) {
  return !!(actual && expected && actual.port === expected.port && actual.ticket === expected.ticket
    && actual.generation === expected.generation);
}

async function bridgeStateOperation(message, sender) {
  const actions = ["identity", "profile-result", "pair-remember", "pair-read", "pair-clear"];
  if (!actions.includes(message.action) || JSON.stringify(message).length > 4096) {
    return { ok: false, reason: "invalid-state-request" };
  }
  const state = await chrome.storage.local.get(["fenglingBridgeProfiles", "fenglingPort",
    "fenglingClientId", "fenglingClientSecret", "fenglingPaired", "fenglingBridgeLegacyMigrated",
    "fenglingPendingPairs", "fenglingPendingPair"]);
  const profiles = { ...record(state.fenglingBridgeProfiles) };
  const pendingPairs = { ...record(state.fenglingPendingPairs) };
  const tabKey = bridgeTabKey(sender.tab.id);
  const tabState = await chrome.storage.session.get([tabKey]);
  let tabPort = Number(tabState[tabKey] || 0);
  let profilesChanged = false;
  let pendingChanged = false;
  let activePort = 0;
  const now = Date.now();
  // 全局 port 将来会随用户明确连接而变化，旧全局身份必须在那之前按原端口
  // 一次性归档，不能在切到另一端口后再次用新的 port 解释旧凭据。
  const legacyMigrated = state.fenglingBridgeLegacyMigrated !== true;
  const legacyPort = Number(state.fenglingPort || 0);
  if (legacyMigrated && validBridgePort(legacyPort)
      && !Object.prototype.hasOwnProperty.call(profiles, String(legacyPort))
      && /^[a-f0-9]{32}$/.test(String(state.fenglingClientId || ""))
      && /^[A-Za-z0-9_-]{40,96}$/.test(String(state.fenglingClientSecret || ""))) {
    profiles[String(legacyPort)] = { clientId: state.fenglingClientId, clientSecret: state.fenglingClientSecret,
      paired: !!state.fenglingPaired, revision: randomIdentityHex(16) };
    profilesChanged = true;
  }
  // 仅新格式首次建立时迁移一次旧票；不能在清理后把旧全局槽重新导入。
  if (state.fenglingPendingPairs === undefined) {
    const legacy = record(state.fenglingPendingPair);
    const parsed = parsedBridgeTicket(legacy.ticket);
    if (parsed && Number.isFinite(legacy.expiresAt) && legacy.expiresAt > now) {
      pendingPairs[String(parsed.port)] = { ...parsed, generation: randomIdentityHex(16),
        expiresAt: Math.min(legacy.expiresAt, now + 5 * 60 * 1000) };
    }
    pendingChanged = true;
  }
  // 过期删除也在同一队列内，不能拿另一个标签早先的过期快照删掉新票。
  for (const [key, pending] of Object.entries(pendingPairs)) {
    if (String(pending && pending.port) !== key || !validPendingPair(pending, now)) {
      delete pendingPairs[key];
      pendingChanged = true;
    }
  }
  async function save() {
    const changes = {};
    if (profilesChanged) changes.fenglingBridgeProfiles = profiles;
    if (pendingChanged) changes.fenglingPendingPairs = pendingPairs;
    if (legacyMigrated) changes.fenglingBridgeLegacyMigrated = true;
    if (activePort) changes.fenglingPort = activePort;
    if (Object.keys(changes).length) await chrome.storage.local.set(changes);
    if (validBridgePort(tabPort) && tabPort !== tabState[tabKey]) {
      await chrome.storage.session.set({ [tabKey]: tabPort });
    }
  }
  let result;
  if (message.action === "pair-remember") {
    const parsed = parsedBridgeTicket(message.ticket);
    if (!parsed) return { ok: false, reason: "pairing-code-invalid" };
    const key = String(parsed.port), previous = pendingPairs[key];
    if (!previous && Object.keys(pendingPairs).length >= 32) return { ok: false, reason: "pairing-busy" };
    const sameTicket = previous && previous.ticket === parsed.ticket;
    // 显式重新连接会使旧协作失效，即使旧 clientId 暂时还没轮换。
    if (!sameTicket || previous.ownerTabId !== sender.tab.id) clearStemContextsForPort(parsed.port);
    const pending = sameTicket ? { ...previous, ownerTabId: sender.tab.id }
      : { ...parsed, ownerTabId: sender.tab.id, generation: randomIdentityHex(16), expiresAt: now + 5 * 60 * 1000 };
    pendingPairs[key] = pending;
    pendingChanged = true;
    tabPort = activePort = parsed.port;
    if ((!sameTicket || previous.ownerTabId !== sender.tab.id)
        && Object.prototype.hasOwnProperty.call(profiles, key)) {
      profiles[key] = { ...record(profiles[key]), revision: randomIdentityHex(16),
        pairGeneration: "", pairOwnerTabId: null };
      profilesChanged = true;
    }
    result = { ok: true, pending };
  } else if (message.action === "pair-read") {
    const requestedPort = Number(message.port || 0);
    if (requestedPort && !validBridgePort(requestedPort)) return { ok: false, reason: "invalid-state-request" };
    let port = requestedPort || tabPort;
    if (!port) {
      const candidates = Object.values(pendingPairs).filter(pending =>
        pending.ownerTabId === undefined || pending.ownerTabId === sender.tab.id);
      if (candidates.length === 1) port = candidates[0].port;
    }
    let pending = pendingPairs[String(port)] || null;
    if (pending && pending.ownerTabId !== undefined && pending.ownerTabId !== sender.tab.id) pending = null;
    if (pending) {
      tabPort = pending.port;
      if (pending.ownerTabId === undefined) {
        pending = { ...pending, ownerTabId: sender.tab.id };
        pendingPairs[String(port)] = pending;
        pendingChanged = true;
      }
    }
    result = { ok: true, pending };
  } else if (message.action === "pair-clear") {
    const expected = record(message.pending), key = String(expected.port);
    const parsed = parsedBridgeTicket(expected.ticket);
    if (!validBridgePort(expected.port) || !parsed || parsed.port !== expected.port
        || !/^[a-f0-9]{32}$/.test(String(expected.generation || ""))) {
      return { ok: false, reason: "invalid-state-request" };
    }
    const pending = pendingPairs[key];
    const profile = profiles[key];
    // TTL 清理可能已移除票据，但显式结束仍须撤销本页保留的在途成功资格。
    const expiredOwned = !pending && profile && profile.pairGeneration
      && profile.pairGeneration === expected.generation && profile.pairOwnerTabId === sender.tab.id;
    const cleared = !!((samePendingPair(pending, expected) && pending.ownerTabId === sender.tab.id) || expiredOwned);
    if (cleared) {
      delete pendingPairs[key]; pendingChanged = true;
      if (profiles[key] && profiles[key].pairGeneration === expected.generation) {
        profiles[key] = { ...profiles[key], revision: randomIdentityHex(16), pairGeneration: "", pairOwnerTabId: null };
        profilesChanged = true;
      }
    }
    result = { ok: true, cleared };
  } else if (message.action === "identity") {
    const parsed = message.pairTicket ? parsedBridgeTicket(message.pairTicket) : null;
    if (message.pairTicket && !parsed) return { ok: false, reason: "pairing-code-invalid" };
    const port = parsed ? parsed.port : Number(message.port || tabPort || state.fenglingPort || 0);
    if (!validBridgePort(port)) return { ok: false, reason: "pairing-required" };
    const key = String(port), pending = pendingPairs[key];
    if (parsed && (!pending || pending.ticket !== parsed.ticket || pending.ownerTabId !== sender.tab.id
        || (message.pending && !samePendingPair(pending, message.pending)))) {
      return { ok: false, reason: "pairing-expired" };
    }
    let profile = { ...record(profiles[key]) };
    // 旧全局身份在操作开始时已按原端口迁移；tombstone 不重新导入。
    const validIdentity = /^[a-f0-9]{32}$/.test(String(profile.clientId || ""))
      && /^[A-Za-z0-9_-]{40,96}$/.test(String(profile.clientSecret || ""));
    if (!validIdentity) {
      profile = { clientId: randomIdentityHex(16), clientSecret: randomIdentityHex(32), paired: false };
    }
    if (parsed && (profile.pairGeneration !== pending.generation || profile.pairOwnerTabId !== sender.tab.id)) {
      profile.pairGeneration = pending.generation;
      profile.pairOwnerTabId = sender.tab.id;
      profile.revision = randomIdentityHex(16);
    }
    if (!/^[a-f0-9]{32}$/.test(String(profile.revision || ""))) profile.revision = randomIdentityHex(16);
    if (JSON.stringify(profile) !== JSON.stringify(profiles[key])) { profiles[key] = profile; profilesChanged = true; }
    tabPort = port;
    result = !parsed && !profile.paired ? { ok: false, reason: "pairing-required" } : {
      ok: true, bridge: { ...profile, port, pairTicket: parsed ? parsed.ticket : "",
        pairGeneration: parsed ? pending.generation : "",
        endpoint: `http://127.0.0.1:${port}/suno-token`,
        helloEndpoint: `http://127.0.0.1:${port}/api/login/helper/hello` }
    };
  } else {
    const bridge = record(message.bridge), key = String(bridge.port), profile = profiles[key];
    if (!validBridgePort(bridge.port) || !["paired", "unpaired", "invalid"].includes(message.result)) {
      return { ok: false, reason: "invalid-state-request" };
    }
    const pending = pendingPairs[key];
    // 请求在期限内已被本机接受，回复却跨过 TTL 时，不能误报首次配对失败。
    // 只接纳当初颁发给本页的那一代成功回复；新票/显式清理会轮换 revision。
    const expiredSuccess = !pending && message.result === "paired" && profile
      && profile.pairGeneration && profile.pairGeneration === bridge.pairGeneration
      && profile.pairOwnerTabId === sender.tab.id;
    const applied = !!(profile && profile.revision && profile.revision === bridge.revision
      && profile.clientId === bridge.clientId && profile.clientSecret === bridge.clientSecret
      && (!bridge.pairTicket || expiredSuccess || (pending && pending.ticket === bridge.pairTicket
        && pending.generation === bridge.pairGeneration && pending.ownerTabId === sender.tab.id)));
    if (applied) {
      if (message.result !== "paired") clearStemContextsForPort(bridge.port);
      profiles[key] = message.result === "invalid"
        ? { clientId: "", clientSecret: "", paired: false, revision: randomIdentityHex(16) }
        : { ...profile, paired: message.result === "paired", revision: randomIdentityHex(16) };
      profilesChanged = true;
    }
    result = { ok: true, applied };
  }
  await save();
  return result;
}

async function postToLocalApp(message) {
  const port = Number(message && message.port);
  const path = String((message && message.path) || "");
  const body = message && message.body;
  if (!Number.isInteger(port) || port < 1024 || port > 65535
      || !LOCAL_POST_PATHS.has(path)
      || !body || typeof body !== "object" || Array.isArray(body)) {
    return { ok: false, status: 0, payload: { reason: "invalid-local-request" } };
  }
  const encoded = JSON.stringify(body);
  if (encoded.length > 65536) {
    return { ok: false, status: 0, payload: { reason: "invalid-local-request" } };
  }
  const requestedTimeout = Number(message.timeoutMs || 0);
  const timeoutMs = Math.max(1000, Math.min(23000, requestedTimeout || 3500));
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), timeoutMs);
  activeLocalRequests += 1;
  try {
    const response = await fetch(`http://127.0.0.1:${port}${path}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: encoded,
      signal: controller.signal
    });
    let payload = {};
    try { payload = await response.json(); } catch (_) {}
    return {
      ok: response.ok,
      status: response.status,
      payload: payload && typeof payload === "object" ? payload : {}
    };
  } catch (_) {
    return { ok: false, status: 0, payload: { reason: "local-network-failed" } };
  } finally {
    clearTimeout(timeout);
    activeLocalRequests -= 1;
    void applyPendingUpdateWhenSafe();
  }
}

// 弹窗只取得健康摘要；Suno content script 仅可请求前置本页、本机白名单
// POST 和上面的固定共享状态操作。不允许任意 URL，不包含业务核心实现。
async function helperHealth() {
  const state = await chrome.storage.local.get([
    "fenglingBridgeProfiles", "fenglingPort", "fenglingClientId", "fenglingClientSecret", "fenglingPaired",
    "fenglingBridgeLegacyMigrated"
  ]);
  const port = Number(state.fenglingPort || 0);
  const profiles = state.fenglingBridgeProfiles || {};
  const profile = profiles[String(port)] || (state.fenglingBridgeLegacyMigrated ? {} : {
    clientId: state.fenglingClientId, clientSecret: state.fenglingClientSecret, paired: state.fenglingPaired
  });
  if (!profile.paired || !profile.clientId || !profile.clientSecret) return {ok: false, reason: "not-paired"};
  const response = await postToLocalApp({port, path: "/api/login/helper/status",
    body: {clientId: profile.clientId, clientSecret: profile.clientSecret}, timeoutMs: 3500});
  const allowed = ["connected", "login-expired", "not-current-browser", "invalid-client", "pairing-required"];
  const reason = String(response.payload.reason || "");
  return {ok: response.ok, connected: response.ok && response.payload.connected === true,
    reason: response.status === 0 ? "local-offline" : allowed.includes(reason) ? reason : "reconnect"};
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (message && message.type === "FENGLING_HELPER_HEALTH"
      && sender.id === chrome.runtime.id && sender.url === chrome.runtime.getURL("popup.html")) {
    helperHealth().then(
      result => sendResponse({ ...result, updatePending: !!pendingUpdateVersion }),
      () => sendResponse({ok: false, reason: "local-offline", updatePending: !!pendingUpdateVersion}));
    return true;
  }
  if (message && message.type === "FENGLING_BRIDGE_STATE") {
    if (!sender || sender.id !== chrome.runtime.id || !validSunoSender(sender)
        || !sender.tab || !Number.isInteger(sender.tab.id) || sender.tab.id < 0
        || (sender.frameId !== undefined && sender.frameId !== 0)) return false;
    queueBridgeState(() => bridgeStateOperation(message, sender)).then(sendResponse,
      () => sendResponse({ ok: false, reason: "local-state-unavailable" }));
    return true;
  }
  if (message && message.type === "FENGLING_STEM_CONTEXT") {
    if (!sender || sender.id !== chrome.runtime.id || !validSunoSender(sender)
        || !sender.tab || !Number.isInteger(sender.tab.id) || sender.tab.id < 0
        || (sender.frameId !== undefined && sender.frameId !== 0)) return false;
    queueBridgeState(() => stemContextOperation(message, sender)).then(sendResponse,
      () => sendResponse({ ok: false, reason: "stem-context-unavailable" }));
    return true;
  }
  if (!message || !validSunoSender(sender)) return false;
  if (message.type === "FENGLING_LOCAL_POST") {
    const stemEvent = message.path === "/api/login/helper/action" && message.body && message.body.stemEvent;
    if ((stemEvent || (message.body && message.body.helperCapabilities))
        && (!sender || sender.id !== chrome.runtime.id || !sender.tab || !Number.isInteger(sender.tab.id)
          || sender.tab.id < 0 || (sender.frameId !== undefined && sender.frameId !== 0))) return false;
    (async () => {
      if (stemEvent) return postStemEvent(message, sender);
      const response = await postToLocalApp(message);
      if (message.path === "/api/login/helper/action" && message.body) {
        await recordStemOffer(message, sender, response);
      }
      return response;
    })().then(
      (result) => sendResponse(result),
      () => sendResponse({ ok: false, status: 0, payload: { reason: "local-network-failed" } })
    );
    return true;
  }
  if (message.type !== "FENGLING_FOCUS_RESULT_TAB") return false;
  const tabId = sender && sender.tab && sender.tab.id;
  const windowId = sender && sender.tab && sender.tab.windowId;
  if (!Number.isInteger(tabId) || !Number.isInteger(windowId)) {
    sendResponse({ ok: false });
    return false;
  }
  (async () => {
    const browserWindow = await chrome.windows.get(windowId);
    if (browserWindow && browserWindow.state === "minimized") {
      await chrome.windows.update(windowId, { state: "normal" });
    }
    await chrome.tabs.update(tabId, { active: true });
    await chrome.windows.update(windowId, { focused: true });
  })().then(
    () => sendResponse({ ok: true }),
    () => sendResponse({ ok: false })
  );
  return true;
});
