// [2026-07-19 扩展加固] 全部异步路径静默降级：任何失败都只表现为界面上的
// 友好状态，绝不允许产生未捕获的 Promise rejection 或未处理异常——
// 那会让 chrome://extensions 里本扩展出现红色“错误”按钮，吓到客户。
(() => {
const EXTENSION_VERSION = "0.7.6";
const CONTENT_SLOT = "__fenglingLoginHelperContent";
const previousContent = globalThis[CONTENT_SLOT];
if (previousContent && previousContent.version === EXTENSION_VERSION && previousContent.current()) return;
if (previousContent && typeof previousContent.stop === "function") previousContent.stop();
const nativeSetTimeout = globalThis.setTimeout.bind(globalThis);
const nativeClearTimeout = globalThis.clearTimeout.bind(globalThis);
const nativeSetInterval = globalThis.setInterval.bind(globalThis);
const nativeClearInterval = typeof globalThis.clearInterval === "function"
  ? globalThis.clearInterval.bind(globalThis) : () => {};
const contentTimeouts = new Set();
const contentIntervals = new Set();
const pendingElementWaits = new Set();
let contentStopped = false;
const contentGeneration = { version: EXTENSION_VERSION, current: contentCurrent, stop: stopContent };
globalThis[CONTENT_SLOT] = contentGeneration;
function contentCurrent() {
  if (contentStopped || globalThis[CONTENT_SLOT] !== contentGeneration) return false;
  try { return !!chrome.runtime.id; } catch (_) { return false; }
}
function stopContent() {
  if (contentStopped) return;
  contentStopped = true;
  for (const timer of contentTimeouts) nativeClearTimeout(timer);
  for (const timer of contentIntervals) nativeClearInterval(timer);
  contentTimeouts.clear();
  contentIntervals.clear();
  for (const cancel of pendingElementWaits) cancel();
  pendingElementWaits.clear();
  finishPageProbe({});
  removeStemPanel();
  removeConnectNotice();
}
function setTimeout(callback, delay) {
  if (!contentCurrent()) return 0;
  const timer = nativeSetTimeout(() => {
    contentTimeouts.delete(timer);
    if (!contentCurrent()) { stopContent(); return; }
    Promise.resolve().then(() => {
      if (!contentCurrent()) { stopContent(); return; }
      return callback();
    }).catch(() => {});
  }, delay);
  contentTimeouts.add(timer);
  return timer;
}
function clearTimeout(timer) {
  contentTimeouts.delete(timer);
  nativeClearTimeout(timer);
}
function setInterval(callback, delay) {
  const timer = nativeSetInterval(() => {
    if (!contentCurrent()) { stopContent(); return; }
    Promise.resolve().then(() => {
      if (!contentCurrent()) { stopContent(); return; }
      return callback();
    }).catch(() => {});
  }, delay);
  contentIntervals.add(timer);
  return timer;
}
const EXTENSION_INSTANCE_ID = (() => {
  try {
    const value = String(chrome.runtime.id || "");
    return /^[a-p]{32}$/.test(value) ? value : "";
  } catch (_) {
    return "";
  }
})();
const PAGE_BRIDGE_SOURCE = "fengling-suno-login-helper";
const PAGE_BRIDGE_VERSION = 1;
const PAGE_REQUEST_KIND = "request-page-token";
const PAGE_RESPONSE_KIND = "page-token";
let lastToken = "";
let lastSentAt = 0;
let projectOpenTask = null;
let activeProbeRequestId = "";
let probeRetryTimers = [];
let activeProbePromise = null;
let resolveActiveProbe = null;
const sendQueue = [];
let currentSendJob = null;
let sendRunner = null;
let resultActionPolling = false;
let lastRefreshAttemptAt = 0;
let activeStemPanel = null;
let restoringStemPanel = false;
let activeStemAutomation = null;
const STEM_CAPABILITY = "stem-web-handoff-v1";
const STEM_SINGLE_SUBMIT_CAPABILITY = "stem-web-single-submit-v1";

function currentBrowserFamily() {
  try {
    const ua = String((navigator && navigator.userAgent) || "");
    if (/\bEdg(?:A|iOS)?\//.test(ua)) return "edge";
    if (/\b(?:Chrome|CriOS)\//.test(ua)) return "chrome";
  } catch (_) {}
  return "";
}

function randomHex(bytes) {
  const values = new Uint8Array(bytes);
  crypto.getRandomValues(values);
  return Array.from(values, (value) => value.toString(16).padStart(2, "0")).join("");
}

function parsePairTicket(value) {
  const ticket = String(value || "").trim().toUpperCase();
  if (!ticket) return null;
  const match = /^(\d{4,5})-([A-HJ-NP-Z2-9]{8})$/.exec(ticket);
  if (!match) return { error: "pairing-code-invalid" };
  const port = Number(match[1]);
  if (!Number.isInteger(port) || port < 1024 || port > 65535) {
    return { error: "pairing-code-invalid" };
  }
  return { ticket, port };
}

function pairingTicketFromHash() {
  try {
    const params = new URLSearchParams(String(location.hash || "").replace(/^#/, ""));
    const parsed = parsePairTicket(params.get("fengling-connect") || "");
    if (!parsed || parsed.error) return "";
    // fragment 不会发给 Suno；扩展读到后立即从地址栏清除，
    // 避免用户复制链接时把一次性配对凭据一起复制。
    params.delete("fengling-connect");
    const nextHash = params.toString();
    history.replaceState(null, "", location.pathname + location.search + (nextHash ? ("#" + nextHash) : ""));
    return parsed.ticket;
  } catch (_) {
    return "";
  }
}

function scrubPairTicketFromHash() {
  try {
    const params = new URLSearchParams(String(location.hash || "").replace(/^#/, ""));
    if (!params.has("fengling-connect")) return;
    params.delete("fengling-connect");
    const nextHash = params.toString();
    history.replaceState(null, "", location.pathname + location.search + (nextHash ? ("#" + nextHash) : ""));
  } catch (_) {}
}

function schedulePairTicketScrub() {
  // Suno 的前端路由在首屏加载或同页 hash 导航时可能把旧 fragment
  // 再写回地址栏。多次幂等清理，确保一次性凭据不会残留供复制。
  for (const delay of [0, 250, 1000, 3000, 8000]) {
    setTimeout(scrubPairTicketFromHash, delay);
  }
}

async function rememberPendingPairFromHash() {
  const ticket = pairingTicketFromHash();
  if (!ticket) return "";
  const result = await bridgeState("pair-remember", { ticket });
  return result.ok ? ticket : "";
}

async function pendingPairState() {
  const result = await bridgeState("pair-read");
  return result.ok ? result.pending : null;
}

async function clearPendingPair(pending) {
  return bridgeState("pair-clear", { pending });
}

async function bridgeState(action, values = {}) {
  if (!contentCurrent()) return { ok: false, reason: "helper-context-ended" };
  try {
    const response = await chrome.runtime.sendMessage({ type: "FENGLING_BRIDGE_STATE", action, ...values });
    if (!contentCurrent()) return { ok: false, reason: "helper-context-ended" };
    return response && typeof response === "object" ? response : { ok: false, reason: "local-state-unavailable" };
  } catch (_) { return { ok: false, reason: "local-state-unavailable" }; }
}

async function localPost(port, path, body, timeoutMs) {
  if (!contentCurrent()) throw new Error("helper-context-ended");
  // Content Script 的网络请求以网页（Suno）为来源，会被 Chrome 的同源和
  // 本地网络访问策略拦截。固定交给扩展 Service Worker 代发；Worker 只接受
  // 白名单本机端口/路径，网页不能借此请求任意地址。
  const response = await chrome.runtime.sendMessage({
    type: "FENGLING_LOCAL_POST",
    port: Number(port || 0),
    path: String(path || ""),
    body: body && typeof body === "object" && !Array.isArray(body) ? body : {},
    timeoutMs: Number(timeoutMs || 0)
  });
  if (!contentCurrent()) throw new Error("helper-context-ended");
  if (!response || typeof response !== "object") {
    throw new Error("local-helper-unavailable");
  }
  return {
    ok: !!response.ok,
    status: Number(response.status || 0),
    async json() {
      return response.payload && typeof response.payload === "object"
        ? response.payload : {};
    }
  };
}

async function bridgeIdentity(pairTicket, pending = null) {
  if (!contentCurrent()) return { error: "helper-context-ended" };
  const parsed = parsePairTicket(pairTicket);
  if (parsed && parsed.error) return parsed;
  const response = await bridgeState("identity", { pairTicket: parsed ? parsed.ticket : "", pending });
  return response.ok && response.bridge ? response.bridge : { error: response.reason || "local-state-unavailable" };
}

async function announceHelper(bridge) {
  // 只告诉本机软件“助手存在 + 当前版本”，不读取也不传 Suno 登录状态。
  // 服务端 observe 不消耗一次性配对码，真正的 token 回传仍是唯一建连动作。
  try {
    const response = await localPost(bridge.port, "/api/login/helper/hello", {
      extensionVersion: EXTENSION_VERSION,
      extensionInstanceId: EXTENSION_INSTANCE_ID,
      browserFamily: currentBrowserFamily(),
      clientId: bridge.clientId,
      clientSecret: bridge.clientSecret,
      pairTicket: bridge.pairTicket
    }, 1800);
    if (response.ok) return { ok: true };
    let payload = {};
    try { payload = await response.json(); } catch (_) {}
    return { ok: false, reason: String(payload.reason || "hello-failed"), message: String(payload.message || "") };
  } catch (_) {
    return { ok: false, reason: "hello-failed" };
  }
}

function safeSongResultUrl(value) {
  const url = String(value || "").trim();
  return /^https:\/\/(?:www\.)?suno\.com\/song\/[0-9A-Za-z_-]+$/.test(url) ? url : "";
}

async function postHelperAction(bridge, extra = {}) {
  const waitSeconds = Math.max(0, Math.min(20, Number(extra.waitSeconds || 0)));
  try {
    const response = await localPost(bridge.port, "/api/login/helper/action", {
      clientId: bridge.clientId,
      clientSecret: bridge.clientSecret,
      helperCapabilities: [STEM_CAPABILITY, STEM_SINGLE_SUBMIT_CAPABILITY],
      ...(extra || {})
    }, waitSeconds > 0 ? 22000 : 1800);
    if (!response.ok) return { ok: false };
    const payload = await response.json();
    return payload && typeof payload === "object" ? payload : { ok: false };
  } catch (_) {
    return { ok: false };
  }
}

async function stemContext(action, values = {}) {
  if (!contentCurrent()) return { ok: false };
  try {
    const response = await chrome.runtime.sendMessage({ type: "FENGLING_STEM_CONTEXT", action, ...values });
    return contentCurrent() && response && typeof response === "object" ? response : { ok: false };
  } catch (_) { return { ok: false }; }
}

async function currentStemAccount() {
  // 复用已存在的正常登录探针，只比较账号归属，不取网页验证数据。
  const probed = await injectPageProbe();
  const token = selectSessionToken([(probed && probed.token) || "", readCookieToken()]);
  const claims = sessionClaims(token);
  return claims ? claims.id : "";
}

function removeStemPanel() {
  const panel = activeStemPanel;
  activeStemPanel = null;
  if (!panel) return;
  try { if (panel.observer) panel.observer.disconnect(); } catch (_) {}
  if (panel.timer) {
    nativeClearInterval(panel.timer);
    contentIntervals.delete(panel.timer);
  }
  try { panel.host.remove(); } catch (_) {}
}

function visibleElement(node) {
  if (!node || node.hidden || (typeof node.getAttribute === "function" && node.getAttribute("aria-hidden") === "true")) return false;
  try {
    const style = getComputedStyle(node);
    return style.display !== "none" && style.visibility !== "hidden";
  } catch (_) { return true; }
}

// Suno 的按钮文字会改大小写（2026-11 起 "Get Stems / MIDI" 变成 "Get stems / MIDI"），
// 精确匹配一律先去掉多余空白、忽略大小写。
function normalizedLabel(value) {
  return String(value || "").replace(/\s*\/\s*/g, " / ").replace(/\s+/g, " ").trim().toLowerCase();
}

function controlByText(scope, text, exact = false) {
  try {
    const wanted = normalizedLabel(text);
    const controls = Array.from((scope || document).querySelectorAll(
      'button,[role="button"],[role="menuitem"],[role="tab"],label'));
    return controls.find(node => {
      if (!visibleElement(node)) return false;
      const label = normalizedLabel(node.getAttribute("aria-label"));
      const value = normalizedLabel(node.textContent || label);
      if (!exact) return value.includes(wanted) || label.includes(wanted);
      // Suno appends entitlement badges such as "Pro" as a second rendered
      // line inside the menu item.  Match the visible primary line exactly,
      // while still rejecting prefix lookalikes such as "Edit song details".
      const lines = String(node.innerText || "").split(/\r?\n/)
        .map(normalizedLabel).filter(Boolean);
      return value === wanted || label === wanted || lines.includes(wanted);
    }) || null;
  } catch (_) { return null; }
}

// 2026-11 起歌曲菜单按钮的名字是 "More options for <歌名>"，之前是 "More options"。
const SONG_MENU_SELECTOR = 'button[aria-label^="More options" i]';
const STEM_MENU_LABELS = ["get stems / midi", "get stems", "stems / midi", "extract stems",
  "extract stems and midi"];

function songIdFromHref(href) {
  try {
    const match = new URL(href || "", location.origin).pathname.match(/^\/song\/([^/]+)\/?$/);
    return match ? match[1] : "";
  } catch (_) { return ""; }
}

function linkedSongIds(scope) {
  const ids = new Set();
  try {
    const anchors = scope && scope.querySelectorAll ? Array.from(scope.querySelectorAll("a[href]")) : [];
    for (const anchor of anchors) {
      const id = songIdFromHref(anchor.getAttribute("href"));
      if (id) ids.add(id);
    }
  } catch (_) {}
  return ids;
}

// Song links inside this menu button's own card or player row.  Stop before a
// container that also holds another song's menu button.
function songMenuCardIds(button) {
  const ids = new Set();
  let node = button;
  for (let depth = 0; node && depth < 8; depth += 1, node = node.parentElement) {
    if (node !== button && node.querySelectorAll && node.querySelectorAll(SONG_MENU_SELECTOR).length > 1) break;
    for (const id of linkedSongIds(node)) ids.add(id);
  }
  return ids;
}

function currentSongTitle() {
  // Song pages are titled "<song title> by <handle> | Suno"; handles contain no spaces.
  const raw = String(document.title || "").replace(/\s*\|\s*Suno\s*$/i, "");
  const cut = raw.lastIndexOf(" by ");
  return (cut > 0 ? raw.slice(0, cut) : raw).trim();
}

function sourceSongMenuButton(action) {
  const sourceId = String((action && action.sourceId) || "");
  if (!sourceId) return null;
  try {
    const candidates = Array.from(document.querySelectorAll(SONG_MENU_SELECTOR)).filter(visibleElement);
    // The song page may render many recommendation cards.  Prefer a button whose
    // own card/player row links to the exact source UUID.
    for (const button of candidates) {
      if (songMenuCardIds(button).has(sourceId)) return button;
    }
    // Since 2026-11 the source song's own action row has no link to itself.  Only
    // on that song's page, accept the button named for this song's title whose
    // card links to no other song.  The Extract dialog is verified again before
    // anything is submitted; never fall back to the first generic menu button.
    if (songIdFromHref(location.href) !== sourceId) return null;
    const title = normalizedLabel(currentSongTitle());
    if (!title) return null;
    for (const button of candidates) {
      if (normalizedLabel(button.getAttribute("aria-label")) !== `more options for ${title}`) continue;
      const ids = songMenuCardIds(button);
      if (ids.size && !ids.has(sourceId)) continue;
      return button;
    }
  } catch (_) {}
  return null;
}

function menuItemNames(node) {
  // Menu items may carry an entitlement badge ("Pro", "New") after the name.
  const names = [node.getAttribute && node.getAttribute("aria-label")];
  const lines = String(node.innerText || "").split(/\r?\n/).map(line => line.trim()).filter(Boolean);
  names.push(lines[0] || node.textContent);
  return names.map(normalizedLabel).filter(Boolean)
    .flatMap(name => [name, name.replace(/\s+(pro|new|beta)$/, "")]);
}

function visibleMenuItem(labels) {
  const wanted = (Array.isArray(labels) ? labels : [labels]).map(normalizedLabel);
  try {
    const menus = Array.from(document.querySelectorAll('[role="menu"]')).filter(visibleElement).reverse();
    for (const menu of menus) {
      const items = Array.from(menu.querySelectorAll('[role="menuitem"],[role="menuitemradio"],button,[role="button"]'));
      const item = items.find(node => visibleElement(node) && menuItemNames(node).some(name => wanted.includes(name)));
      if (item) return item;
    }
  } catch (_) {}
  return null;
}

function visibleMenuControl(text, exact = true) {
  if (exact) return visibleMenuItem([text]);
  try {
    const menus = Array.from(document.querySelectorAll('[role="menu"]')).filter(visibleElement).reverse();
    for (const menu of menus) {
      const control = controlByText(menu, text, false);
      if (control) return control;
    }
  } catch (_) {}
  return null;
}

// The Extract dialog links to the song it will split.  Submit only when that link
// is the source song, or when the dialog shows no song link and the menu button
// itself was matched by a link to the source song.
function stemDialogMatchesSource(dialog, sourceId, menuButton) {
  const ids = linkedSongIds(dialog);
  if (ids.size) return ids.size === 1 && ids.has(sourceId);
  return !!menuButton && songMenuCardIds(menuButton).has(sourceId);
}

// Exposed only in the extension's isolated content world for deterministic DOM
// regression fixtures.  Web pages cannot access this isolated-world object.
contentGeneration.testSourceSongMenuButton = sourceSongMenuButton;
contentGeneration.testVisibleMenuControl = visibleMenuControl;
contentGeneration.testVisibleMenuItem = visibleMenuItem;
contentGeneration.testStemMenuLabels = STEM_MENU_LABELS;
contentGeneration.testStemDialogMatchesSource = stemDialogMatchesSource;
contentGeneration.testScrubProjectRequestFromHash = scrubProjectRequestFromHash;

function captchaVisible() {
  try {
    const frames = Array.from(document.querySelectorAll(
      'iframe[title*="captcha" i],iframe[src*="captcha" i],iframe[src*="challenge" i],iframe[src*="turnstile" i]'));
    if (frames.some(visibleElement)) return true;
    // Only inspect visible modal/challenge containers. Scanning main/body can
    // match hidden framework copy and falsely claim that Suno asked for a
    // challenge while the normal Extract dialog is still active.
    return Array.from(document.querySelectorAll(
      '[role="dialog"],dialog[open],[aria-modal="true"],[data-testid*="captcha" i],'
      + '[class*="captcha" i],[id*="captcha" i]')).some(node => {
      if (!visibleElement(node)) return false;
      const text = String(node.innerText || node.textContent || "").toLowerCase();
      return text.includes("verify you are human") || text.includes("security verification")
        || text.includes("security check") || text.includes("完成验证")
        || text.includes("安全验证") || text.includes("人机验证");
    });
  } catch (_) { return false; }
}

contentGeneration.testCaptchaVisible = captchaVisible;

async function sendStemProgress(action, kind) {
  try {
    const bridge = await bridgeIdentity("");
    const accountId = await currentStemAccount();
    const current = await stemContext("read", { bridge, accountId });
    if (!current.ok || !current.opened || current.action.commandId !== action.commandId
        || location.href !== action.url) return false;
    const result = await postHelperAction(bridge, { stemEvent: { commandId: action.commandId,
      handoffId: action.handoffId, kind } });
    return !!(result && result.ok);
  } catch (_) { return false; }
}

function beginStemResultChecks(action, status = null) {
  const commandId = action.commandId;
  let verifying = false;
  const tick = async () => {
    if (!contentCurrent() || activeStemPanel?.commandId !== commandId
        || activeStemAutomation?.commandId !== commandId || location.href !== action.url
        || Date.now() >= action.expiresAt * 1000) return;
    if (status && captchaVisible()) {
      if (!verifying) {
        verifying = true;
        status.textContent = "请在 Suno 完成网页验证。随后风聆会核对原任务，请勿再次点击分轨。";
        await sendStemProgress(action, "verification-required");
      }
    } else {
      if (verifying) status.textContent = "网页验证已结束，正在读取原任务。请勿再次点击分轨。";
      verifying = false;
      await sendStemProgress(action, "check-results");
    }
    setTimeout(tick, 10000);
  };
  setTimeout(tick, 4000);
}

async function automateOfficialStemSubmission(context, status) {
  const action = context.action;
  if (!action || action.automation === "manual" || location.href !== action.url) return;
  if (activeStemAutomation && activeStemAutomation.commandId === action.commandId) return;
  activeStemAutomation = { commandId: action.commandId };
  if (action.automation === "monitor" || context.submitLocked) {
    status.textContent = "原提交已锁定，正在自动等待并取回结果，不会再次点击分轨。";
    beginStemResultChecks(action);
    return;
  }
  const modeName = action.mode === "auto_split" ? "Auto split" : "Split from mix";
  status.textContent = "正在打开 Suno 分轨窗口并选择音轨……";
  const more = await waitForElement(() => sourceSongMenuButton(action), 15000);
  if (!more) { status.textContent = "没有找到本曲的菜单按钮；本次未提交。请回风聆核对原任务。"; return; }
  more.click();
  // Newer layouts may list the stems entry directly; otherwise it sits under Edit.
  let stems = await waitForElement(() => visibleMenuItem(STEM_MENU_LABELS), 1500);
  if (!stems) {
    const edit = await waitForElement(() => visibleMenuItem(["Edit"]), 8000);
    if (!edit) { status.textContent = "没有找到编辑菜单，Suno 页面可能已变化；本次未提交。"; return; }
    edit.click();
    stems = await waitForElement(() => visibleMenuItem(STEM_MENU_LABELS), 8000);
  }
  if (!stems) { status.textContent = "没有找到分轨入口，账号可能暂无该功能（需要 Suno Pro）；本次未提交。"; return; }
  stems.click();
  const dialog = await waitForElement(() => Array.from(document.querySelectorAll('[role="dialog"],dialog[open]'))
    .find(node => visibleElement(node) && /Extract\s+Stems/i.test(String(node.textContent || ""))) || null, 12000);
  if (!dialog) { status.textContent = "分轨窗口没有打开；本次未提交。"; return; }
  if (!stemDialogMatchesSource(dialog, String(action.sourceId || ""), more)) {
    status.textContent = "分轨窗口里的歌曲和本次任务对不上，已停止，没有提交，不会扣积分。请回风聆重新开始。";
    return;
  }
  const modeControl = controlByText(dialog, modeName, false);
  if (!modeControl) { status.textContent = "Suno 分轨方式已变化；本次未提交，避免选错音轨。"; return; }
  modeControl.click();
  const extract = await waitForElement(() => controlByText(dialog, "Extract", true), 5000);
  if (!extract || extract.disabled || extract.getAttribute("aria-disabled") === "true") {
    status.textContent = "分轨按钮当前不可用；本次未提交，请检查账号权限。"; return;
  }
  status.textContent = "已选好音轨，正在锁定本次提交……";
  if (!await sendStemProgress(action, "submit-starting")) {
    status.textContent = "本机未能确认一次性提交授权。风聆会读取原任务，请勿再次点击分轨。";
    beginStemResultChecks(action);
    return;
  }
  if (!contentCurrent() || activeStemPanel?.commandId !== action.commandId
      || activeStemAutomation?.commandId !== action.commandId || location.href !== action.url) return;
  // The source and control can change while the durable authorization is in flight.
  if (dialog.isConnected !== false && visibleElement(dialog) && !captchaVisible()
      && stemDialogMatchesSource(dialog, String(action.sourceId || ""), more)
      && controlByText(dialog, "Extract", true) === extract
      && !extract.disabled && extract.getAttribute("aria-disabled") !== "true") {
    try { extract.click(); } catch (_) {
      // A thrown click can still have dispatched a request. Reconcile read-only.
    }
  }
  // A closed dialog, optimistic spinner, or existing tracks are not a receipt.
  // Keep the durable one-shot lock and let the app validate real result banks.
  status.textContent = "提交结果尚待确认。风聆会读取原任务，请勿再次点击分轨。";
  beginStemResultChecks(action, status);
}

// 0.7.6：浏览器里的 Suno 账号和风聆连接的不是同一个时，软件拒收登录，以前只有
// 助手自己知道，客户在网页上看不到任何提示。这里在页面右上角给一条可关闭的说明。
// 只用于两种已通过配对校验的换号拒绝；邮箱登录客户的「不是当前登录来源」不打扰。
const CONNECT_NOTICE_REASONS = {
  "account-conflict": "这个浏览器里登录的 Suno 账号，和风聆Studio里连接的不是同一个。",
  "paired-account-conflict": "这个浏览器里登录的 Suno 账号，和风聆Studio里连接的不是同一个。",
};
let activeConnectNotice = null;
const dismissedConnectNotices = new Set();

function removeConnectNotice() {
  const notice = activeConnectNotice;
  activeConnectNotice = null;
  try { if (notice) notice.host.remove(); } catch (_) {}
}

function showConnectNotice(reason) {
  const lead = CONNECT_NOTICE_REASONS[reason];
  if (!lead || dismissedConnectNotices.has(reason) || !contentCurrent()) return;
  if (activeConnectNotice && activeConnectNotice.reason === reason) return;
  if (!document.body || typeof document.createElement !== "function") return;
  removeConnectNotice();
  const host = document.createElement("div");
  const root = host.attachShadow({ mode: "closed" });
  const style = document.createElement("style");
  style.textContent = ":host{position:fixed;right:14px;top:14px;width:min(330px,calc(100vw - 28px));z-index:2147483000;font:13px/1.5 system-ui;color:#202333}section{padding:12px 14px;border:1px solid #f0c36d;border-radius:12px;background:#fffaf0;box-shadow:0 6px 28px #0002}header{display:flex;justify-content:space-between;gap:12px;align-items:center;font-weight:600}p{margin:7px 0 0;color:#55576b}button{font:inherit;cursor:pointer;border:1px solid #e5d3a8;background:white;color:#666;border-radius:8px;padding:1px 6px}";
  const card = document.createElement("section");
  card.setAttribute("aria-label", "风聆连接提示");
  const header = document.createElement("header");
  const title = document.createElement("span");
  title.textContent = "风聆 · 没有连上";
  const close = document.createElement("button");
  close.textContent = "关闭";
  close.setAttribute("aria-label", "关闭风聆连接提示");
  const first = document.createElement("p");
  first.textContent = lead;
  const second = document.createElement("p");
  second.textContent = "要改用这个账号：回风聆点「更换 Suno 账号」，再重新连接。要继续用原来的账号：在这里退出，换回原账号登录。";
  header.append(title, close);
  card.append(header, first, second);
  root.append(style, card);
  document.body.append(host);
  activeConnectNotice = { host, reason };
  close.addEventListener("click", event => {
    if (!event.isTrusted) return;
    dismissedConnectNotices.add(reason);
    removeConnectNotice();
  });
}

contentGeneration.testShowConnectNotice = showConnectNotice;

function showStemPanel(context) {
  const action = context && context.action;
  if (!contentCurrent() || !action || !context.opened || location.href !== action.url) return;
  if (activeStemPanel && activeStemPanel.commandId === action.commandId) return;
  if (!document.body || typeof document.createElement !== "function") return;
  removeStemPanel();
  const host = document.createElement("div");
  // 闭合 shadow root 中也只有通用文案；没有 task、账号或配对字段。
  const root = host.attachShadow({ mode: "closed" });
  const style = document.createElement("style");
  style.textContent = ":host{position:fixed;left:14px;bottom:14px;width:min(310px,calc(100vw - 28px));z-index:2147483000;font:13px/1.5 system-ui;color:#202333}section{padding:12px 14px;border:1px solid #d4d1e9;border-radius:12px;background:#fff;box-shadow:0 6px 28px #0002}header{display:flex;justify-content:space-between;gap:12px;align-items:center;font-weight:600}p{margin:7px 0;color:#55576b}button{font:inherit;cursor:pointer;border:1px solid #d4d1e9;background:#f4f1ff;color:#403878;border-radius:8px;padding:7px 9px}button:disabled{cursor:default;opacity:.65}header button{padding:1px 6px;background:white;color:#666}small{display:block;margin-top:7px;color:#737584}";
  const card = document.createElement("section");
  card.setAttribute("aria-label", "风聆分轨协作");
  const header = document.createElement("header");
  const title = document.createElement("span");
  title.textContent = "风聆 · 官网分轨协作";
  const close = document.createElement("button");
  close.textContent = "关闭";
  close.setAttribute("aria-label", "关闭分轨协作提示");
  const instruction = document.createElement("p");
  const modeLabel = action.mode === "auto_split" ? "乐器多轨" : "人声与伴奏";
  if (action.automation === "manual") {
    instruction.textContent = `请在本曲的 Suno 菜单中选择分轨，模式：${modeLabel}。`;
  } else if (action.automation === "monitor" || context.submitLocked) {
    instruction.textContent = "原任务已保留。风聆会读取官网结果。";
  } else {
    instruction.textContent = `风聆会尝试提交一次${modeLabel}。如弹出安全验证，请在 Suno 完成验证。`;
  }
  const button = document.createElement("button");
  button.textContent = "官网操作完成，回风聆取回";
  button.disabled = !!context.checkRequested;
  const status = document.createElement("small");
  status.setAttribute("role", "status");
  status.textContent = context.checkRequested ? "已请求检测，请回到风聆查看结果。" : "这里只读取分轨结果，不会再次生成或扣积分。";
  header.append(title, close);
  card.append(header, instruction, button, status);
  root.append(style, card);
  document.body.append(host);
  const panel = { host, commandId: action.commandId, observer: null };
  activeStemPanel = panel;
  void automateOfficialStemSubmission(context, status);
  close.addEventListener("click", event => {
    if (!event.isTrusted || activeStemPanel !== panel) return;
    removeStemPanel();
    void stemContext("clear", { commandId: action.commandId, handoffId: action.handoffId });
  });
  button.addEventListener("click", async event => {
    if (!event.isTrusted || button.disabled || activeStemPanel !== panel) return;
    button.disabled = true;
    status.textContent = "正在核对本次连接并请求读取结果……";
    try {
      const bridge = await bridgeIdentity("");
      const accountId = await currentStemAccount();
      const current = await stemContext("read", { bridge, accountId });
      if (!current.ok || !current.opened || current.checkRequested
          || current.action.commandId !== action.commandId || location.href !== action.url) {
        status.textContent = "本次协作已失效或已处理，请回到风聆继续；不要重复分轨。";
        return;
      }
      const result = await postHelperAction(bridge, { stemEvent: { commandId: action.commandId,
        handoffId: action.handoffId, kind: "check-results" } });
      status.textContent = result && result.ok
        ? "已请求检测，请回到风聆查看进度和结果。"
        : "请求结果暂未确认，请回到风聆继续检测；不要重复分轨。";
    } catch (_) {
      status.textContent = "本次协作无法继续，请回到风聆查看；不要重复分轨。";
    }
  });
  const avoidOfficialDialog = () => {
    if (activeStemPanel !== panel) return;
    // 官网打开分轨/验证弹层时整个提示让位，不覆盖官方交互区域。
    const selector = 'dialog[open], [role="dialog"], [aria-modal="true"], iframe[title*="captcha" i], iframe[title*="challenge" i]';
    const dialog = Array.from(document.querySelectorAll(selector)).find(visibleElement)
      || (() => { try { const one = document.querySelector(selector); return visibleElement(one) ? one : null; } catch (_) { return null; } })();
    host.style.display = dialog || location.href !== action.url ? "none" : "block";
  };
  if (typeof MutationObserver === "function") {
    panel.observer = new MutationObserver(avoidOfficialDialog);
    panel.observer.observe(document.body, { childList: true, subtree: true, attributes: true,
      attributeFilter: ["open", "role", "aria-modal", "title"] });
  }
  avoidOfficialDialog();
  panel.timer = setInterval(async () => {
    const live = await stemContext("peek");
    if (!live.ok) { removeStemPanel(); return; }
    avoidOfficialDialog();
  }, 5000);
}

async function restoreStemPanel() {
  if (restoringStemPanel || !contentCurrent()) return;
  restoringStemPanel = true;
  try {
    const exists = await stemContext("peek");
    if (!exists.ok) { removeStemPanel(); return; }
    const bridge = await bridgeIdentity("");
    const accountId = await currentStemAccount();
    const context = await stemContext("read", { bridge, accountId });
    if (!context.ok) { removeStemPanel(); return; }
    showStemPanel(context);
  } catch (_) {
    removeStemPanel();
  } finally { restoringStemPanel = false; }
}

async function acceptStemAction(bridge, action) {
  // Worker 已从认证长轮询的响应登记严格校验后的有限命令。
  // 网页 postMessage、DOM 点击或 URL 参数不能建立此上下文。
  const accountId = await currentStemAccount();
  const previouslySynced = sessionClaims(lastToken);
  if (!previouslySynced || previouslySynced.id !== accountId) return;
  const armed = await stemContext("arm", { bridge, accountId,
    commandId: action.commandId, handoffId: action.handoffId });
  if (!armed.ok) return;
  if (!await focusCurrentSunoTab()) return;
  const ack = await postHelperAction(bridge, { stemEvent: {
    commandId: armed.action.commandId, handoffId: armed.action.handoffId, kind: "opened" } });
  if (!ack || !ack.ok || !contentCurrent()) return;
  if (location.href !== armed.action.url) location.assign(armed.action.url);
  else await restoreStemPanel();
}

async function focusCurrentSunoTab() {
  try {
    if (!contentCurrent()) return false;
    const result = await chrome.runtime.sendMessage({ type: "FENGLING_FOCUS_RESULT_TAB" });
    return contentCurrent() && !!(result && result.ok);
  } catch (_) {
    return false;
  }
}

async function pollResultAction() {
  if (resultActionPolling || !["suno.com", "www.suno.com"].includes(location.hostname)) return;
  resultActionPolling = true;
  let chainNext = false;
  try {
    const bridge = await bridgeIdentity("");
    if (!bridge || bridge.error || !bridge.paired) return;
    // 长轮询最多等待 20 秒；有结果时服务端立即唤醒。这样后台标签页也能
    // 及时接单，同时把空请求从每秒一次降到约每 20 秒一次。
    const pollStarted = Date.now();
    const payload = await postHelperAction(bridge, { waitSeconds: 20 });
    // 0.7.6：Chrome 会把隐藏 5 分钟以上的标签页计时器节流到约每分钟一次，续期命令
    // 可能落在空窗里。服务端确实等过（≥1 秒）才紧接着发下一次，不经计时器；
    // 立即返回的失败仍由每秒的计时器兜底，不会空转。
    chainNext = Date.now() - pollStarted >= 1000;
    const action = payload && payload.action;
    const commandId = String((action && action.commandId) || "");
    if (commandId && action.kind === "open-stems") {
      await acceptStemAction(bridge, action);
      return;
    }
    if (commandId && action.kind === "refresh-login") {
      await safeSendLoginState(true);
      return;
    }
    const url = safeSongResultUrl(action && action.url);
    if (!commandId || !url || action.kind !== "open-song") return;
    // 先让 service worker 把这个准确的 Profile/标签页前置；做不到就不确认，
    // 让 App 明确提示用户，而不是静默在后台标签页跳转。
    if (!await focusCurrentSunoTab()) return;
    const ack = await postHelperAction(bridge, { ackCommandId: commandId });
    if (!ack || !ack.ok) return;
    if (contentCurrent() && location.href !== url) location.assign(url);
  } catch (_) {
  } finally {
    resultActionPolling = false;
    if (chainNext && contentCurrent()) Promise.resolve().then(() => pollResultAction()).catch(() => {});
  }
}

async function updateBridgeProfile(bridge, result) {
  // Worker 比较本次请求的身份和 revision；迟到的失败不能撤销后来成功的连接。
  return bridgeState("profile-result", { bridge, result });
}

function waitForElement(find, timeoutMs = 20000) {
  return new Promise((resolve) => {
    const complete = (value) => {
      pendingElementWaits.delete(cancel);
      resolve(value);
    };
    const cancel = () => complete(null);
    pendingElementWaits.add(cancel);
    const started = Date.now();
    const tick = () => {
      if (!contentCurrent()) { cancel(); return; }
      let found = null;
      try { found = find(); } catch (_) {}
      if (found || Date.now() - started >= timeoutMs) {
        complete(found || null);
        return;
      }
      setTimeout(tick, 250);
    };
    tick();
  });
}

function requestedProject() {
  try {
    const params = new URLSearchParams(String(location.hash || "").replace(/^#/, ""));
    const id = String(params.get("project") || "").trim();
    const title = String(params.get("title") || "").trim();
    if (!/^[0-9a-f-]{36}$/i.test(id) || !title) return null;
    return { id, title };
  } catch (_) {
    return null;
  }
}

function scrubProjectRequestFromHash() {
  try {
    const params = new URLSearchParams(String(location.hash || "").replace(/^#/, ""));
    if (!params.has("project") && !params.has("title")) return;
    params.delete("project");
    params.delete("title");
    const nextHash = params.toString();
    history.replaceState(null, "", location.pathname + location.search + (nextHash ? ("#" + nextHash) : ""));
  } catch (_) {}
}

function buttonWithText(scope, text, exact = false) {
  try {
    return Array.from((scope || document).querySelectorAll("button")).find((button) => {
      const value = String(button.textContent || "").trim();
      return exact ? value === text : value.includes(text);
    }) || null;
  } catch (_) {
    return null;
  }
}

async function openRequestedProject() {
  if (!contentCurrent()) return { ok: false, reason: "helper-context-ended" };
  const target = requestedProject();
  if (!target || !location.pathname.startsWith("/studio")) return { ok: false, reason: "no-project" };
  scrubProjectRequestFromHash();

  const activeProject = () => Array.from(document.querySelectorAll("button")).find((button) => {
    const image = button.querySelector('img[alt="Studio Project Image"]');
    return !!image && String(button.textContent || "").trim() === target.title;
  }) || null;
  if (activeProject()) return { ok: true, reason: "already-open" };

  const projectMenu = await waitForElement(() => Array.from(document.querySelectorAll("button")).find((button) =>
    !!button.querySelector('img[alt="Studio Project Image"]')) || null);
  if (!projectMenu || !contentCurrent()) return { ok: false, reason: "project-menu-missing" };
  try { projectMenu.click(); } catch (_) { return { ok: false, reason: "project-menu-failed" }; }

  const openButton = await waitForElement(() => buttonWithText(document, "Open Project", true));
  if (!openButton || !contentCurrent()) return { ok: false, reason: "open-button-missing" };
  try { openButton.click(); } catch (_) { return { ok: false, reason: "open-button-failed" }; }

  const dialog = await waitForElement(() => document.querySelector('[role="dialog"]'));
  if (!dialog) return { ok: false, reason: "project-list-missing" };
  const targetButton = await waitForElement(() => Array.from(dialog.querySelectorAll("button")).find((button) => {
    const text = String(button.textContent || "").trim();
    return text.includes(target.title) && !!button.querySelector('img[alt^="Cover for"]');
  }) || null);
  if (!targetButton || !contentCurrent()) return { ok: false, reason: "target-missing" };
  try { targetButton.click(); } catch (_) { return { ok: false, reason: "target-open-failed" }; }

  const opened = await waitForElement(activeProject, 12000);
  return opened ? { ok: true, reason: "opened" } : { ok: false, reason: "not-confirmed" };
}

function safeOpenRequestedProject() {
  if (projectOpenTask) return projectOpenTask;
  try {
    projectOpenTask = Promise.resolve(openRequestedProject()).catch(() => ({ ok: false, reason: "error" }));
  } catch (_) {
    projectOpenTask = Promise.resolve({ ok: false, reason: "error" });
  }
  return projectOpenTask;
}

function sessionClaims(token, minTtl = 30) {
  if (!isLikelyJwt(token)) return null;
  try {
    const part = token.split(".")[1].replace(/-/g, "+").replace(/_/g, "/");
    const value = JSON.parse(decodeURIComponent(Array.from(atob(part + "=".repeat((4 - part.length % 4) % 4)),
      (c) => "%" + c.charCodeAt(0).toString(16).padStart(2, "0")).join("")));
    if (!value || typeof value !== "object" || Array.isArray(value)) return null;
    const id = Object.prototype.hasOwnProperty.call(value, "suno.com/claims/user_id")
      ? value["suno.com/claims/user_id"] : value.sub;
    const now = Date.now() / 1000;
    if (value["suno.com/claims/visitor"] === true || typeof id !== "string" || !id.trim()
        || typeof value.exp !== "number" || !Number.isFinite(value.exp) || value.exp <= now + minTtl) return null;
    for (const key of ["nbf", "iat"]) {
      if (key in value && (typeof value[key] !== "number" || !Number.isFinite(value[key])
          || value[key] <= 0 || value[key] > now + 60)) return null;
    }
    return { id: id.trim(), exp: value.exp, iat: value.iat || 0 };
  } catch (_) { return null; }
}

function selectSessionToken(tokens) {
  const valid = Array.from(new Set(tokens)).map(token => ({token, claims: sessionClaims(token)}))
    .filter(item => item.claims);
  if (new Set(valid.map(item => item.claims.id)).size !== 1) return "";
  valid.sort((a, b) => b.claims.iat - a.claims.iat || b.claims.exp - a.claims.exp);
  return valid[0].token;
}

function readCookieToken() {
  // [2026-07-19 扩展加固] 逐个 cookie 容错：非法百分号编码会让
  // decodeURIComponent 抛 URIError，曾导致未捕获 rejection 并在扩展页显示“错误”。
  let items = [];
  try {
    items = String(document.cookie || "").split(/;\s*/).filter(Boolean);
  } catch (_) {
    return "";
  }
  const candidates = [];
  for (const item of items) {
    const idx = item.indexOf("=");
    if (idx <= 0) continue;
    const name = item.slice(0, idx);
    if (!(name === "__session" || name.startsWith("__session"))) continue;
    try {
      const value = decodeURIComponent(item.slice(idx + 1));
      if (value) candidates.push(value);
    } catch (_) {
      // 单个 cookie 解码失败：跳过，不影响整体
    }
  }
  return selectSessionToken(candidates);
}

function readLocalPayload() {
  let deviceId = "";
  try {
    deviceId = localStorage.getItem("ajs_anonymous_id") || "";
  } catch (_) {}
  return { deviceId };
}

function injectPageProbe() {
  if (!contentCurrent()) return Promise.resolve({});
  // [2026-07-21 CSP 修复] 页面探针由 manifest 直接注入 MAIN world。
  // 隔离环境只通过 window.postMessage 发出带编号的请求，不再创建内联 <script>；
  // 因而不会触发 Suno 的 script-src Content Security Policy 错误。
  if (activeProbePromise) return activeProbePromise;
  activeProbeRequestId = `${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
  activeProbePromise = new Promise((resolve) => { resolveActiveProbe = resolve; });
  for (const delay of [650, 1800, 2800]) {
    probeRetryTimers.push(setTimeout(() => postPageProbeRequest(activeProbeRequestId), delay));
  }
  // MAIN world 的单次 Clerk getToken 最长 2.5 秒。5.8 秒总窗口可覆盖
  // “首轮超时 + 排队重试”，避免慢 Intel/弱网环境过早误报未登录。
  probeRetryTimers.push(setTimeout(() => finishPageProbe({}), 5800));
  postPageProbeRequest(activeProbeRequestId);
  return activeProbePromise;
}

function postPageProbeRequest(requestId) {
  if (!requestId || !contentCurrent()) return;
  try {
    window.postMessage({
      source: PAGE_BRIDGE_SOURCE,
      version: PAGE_BRIDGE_VERSION,
      kind: PAGE_REQUEST_KIND,
      requestId
    }, location.origin);
  } catch (_) {}
}

function finishPageProbe(payload) {
  const resolve = resolveActiveProbe;
  for (const timer of probeRetryTimers) clearTimeout(timer);
  probeRetryTimers = [];
  activeProbeRequestId = "";
  activeProbePromise = null;
  resolveActiveProbe = null;
  if (resolve) {
    try { resolve(payload || {}); } catch (_) {}
  }
}

function isLikelyJwt(value) {
  return typeof value === "string"
    && value.length >= 80
    && value.length <= 8192
    && /^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$/.test(value);
}

function normalizePagePayload(value) {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const token = value.token;
  if (typeof token !== "string") return null;
  if (token && !isLikelyJwt(token)) return null;
  const ts = Number(value.ts);
  if (!Number.isFinite(ts) || Math.abs(Date.now() - ts) > 60000) return null;
  const meta = value.tokenMeta;
  return {
    token,
    tokenSource: token ? "suno-dev-extension-clerk" : "",
    tokenMeta: {
      clerk: !!(meta && typeof meta === "object" && meta.clerk),
      session: !!(meta && typeof meta === "object" && meta.session),
      len: token.length,
      ts
    }
  };
}

window.addEventListener("message", (event) => {
  if (!contentCurrent()) return;
  if (event.source !== window) return;
  if (event.origin !== location.origin) return;
  if (!event.data || event.data.source !== PAGE_BRIDGE_SOURCE) return;
  if (event.data.version !== PAGE_BRIDGE_VERSION) return;
  if (event.data.kind !== PAGE_RESPONSE_KIND) return;
  if (!event.data.requestId || event.data.requestId !== activeProbeRequestId) return;
  const payload = normalizePagePayload(event.data.payload);
  if (!payload) return;
  if (payload.token) {
    finishPageProbe(payload);
  }
});

async function sendLoginState(force, pairTicket = "", pending = null) {
  // [2026-07-19 扩展加固] 函数体整体兜底并返回结果对象，
  // 让调用方（含 popup）能区分“已发送 / 未登录 / 未连接软件”。
  try {
    if (!["suno.com", "www.suno.com"].includes(location.hostname)) return { ok: false, reason: "not-suno" };
    const bridge = await bridgeIdentity(pairTicket, pending);
    if (!contentCurrent()) return { ok: false, reason: "helper-context-ended" };
    if (bridge.error) return { ok: false, reason: bridge.error };
    const helperHello = await announceHelper(bridge);
    if (!contentCurrent()) return { ok: false, reason: "helper-context-ended" };
    if (helperHello && helperHello.reason === "extension-too-old") return helperHello;
    const cookieToken = readCookieToken();
    const localPayload = readLocalPayload();
    // 手动点击必须等一次当前页面的实时结果，不能沿用旧 Clerk token；
    // Cookie 读不到时，自动发送也等待探针，兼容 HttpOnly/策略差异。
    const probedPayload = (force || !cookieToken) ? await injectPageProbe() : {};
    if (!contentCurrent()) return { ok: false, reason: "helper-context-ended" };
    const clerkToken = (probedPayload && probedPayload.token) || "";
    // Re-read after the probe: a refresh may have replaced the cookie.
    const token = selectSessionToken([clerkToken, readCookieToken()]);
    if (!token) {
      return { ok: false, reason: "no-token" };
    }
    const now = Date.now();
    const observedAccount = sessionClaims(token);
    if (observedAccount) await stemContext("account", { bridge, accountId: observedAccount.id });
    if (!force && token === lastToken && now - lastSentAt < 10000) return { ok: true, reason: "throttled" };
    const payload = {
      token,
      tokenSource: clerkToken ? (probedPayload.tokenSource || "suno-dev-extension-clerk") : "suno-dev-extension-cookie",
      tokenMeta: clerkToken ? probedPayload.tokenMeta : { clerk: false, session: false, ts: now },
      deviceId: localPayload.deviceId,
      ts: now,
      extension: "suno-dev-login-helper",
      extensionVersion: EXTENSION_VERSION,
      extensionInstanceId: EXTENSION_INSTANCE_ID,
      browserFamily: currentBrowserFamily(),
      clientId: bridge.clientId,
      clientSecret: bridge.clientSecret,
      pairTicket: bridge.pairTicket
    };
    const res = await localPost(bridge.port, "/suno-token", payload, 3200);
    if (res.ok) {
      const updated = await updateBridgeProfile(bridge, "paired");
      if (!updated.ok || !updated.applied) return { ok: false, reason: "pairing-state-changed" };
      lastToken = token;
      lastSentAt = now;
      removeConnectNotice();
      return { ok: true, reason: "sent" };
    }
    let errorPayload = {};
    try { errorPayload = await res.json(); } catch (_) {}
    const reason = String(errorPayload.reason || "send-failed");
    if (res.status === 409) showConnectNotice(reason);
    if (reason === "invalid-client") {
      // 软件端已经不再认可这组扩展身份时，不能只把“已配对”改成 false：
      // 否则下次仍会带着同一组失效密钥请求，输入新配对码也会继续被拒绝。
      await updateBridgeProfile(bridge, "invalid");
    } else if (["pairing-required", "account-bind-failed", "disconnected"].includes(reason)) {
      await updateBridgeProfile(bridge, "unpaired");
    }
    return { ok: false, reason, message: String(errorPayload.message || "") };
  } catch (_) {
    return { ok: false, reason: "send-failed" };
  }
}

function safeSendLoginState(force, pairTicket = "", pending = null) {
  // [2026-07-19 扩展加固] 统一调用入口：吞掉一切同步/异步异常，
  // 所有定时器、事件监听、顶层调用都走这里。队列一次只跑一个 POST；
  // 同类触发合并到同一 job，既不乱序，也不会被持续轮询“饿死”。
  try {
    if (!contentCurrent()) return Promise.resolve({ ok: false, reason: "helper-context-ended" });
    return new Promise((resolve) => {
      let job = null;
      if (force) {
        const samePair = item => item.force && item.pairTicket === pairTicket
          && ((item.pending && item.pending.generation) || "") === ((pending && pending.generation) || "");
        if (currentSendJob && samePair(currentSendJob)) job = currentSendJob;
        if (!job) job = sendQueue.find(samePair) || null;
      } else {
        job = currentSendJob || sendQueue[0] || null;
      }
      if (!job) {
        job = { force: !!force, pairTicket: String(pairTicket || ""), pending, waiters: [] };
        sendQueue.push(job);
      }
      job.waiters.push(resolve);
      runSendQueue();
    });
  } catch (_) {
    return Promise.resolve({ ok: false, reason: "error" });
  }
}

function runSendQueue() {
  if (sendRunner) return sendRunner;
  sendRunner = (async () => {
    while (sendQueue.length) {
      const job = sendQueue.shift();
      currentSendJob = job;
      let result = { ok: false, reason: "error" };
      try {
        result = await sendLoginState(job.force, job.pairTicket, job.pending);
      } catch (_) {}
      currentSendJob = null;
      for (const resolve of job.waiters.splice(0)) {
        try { resolve(result); } catch (_) {}
      }
    }
  })().catch(() => {}).finally(() => {
    currentSendJob = null;
    sendRunner = null;
    if (sendQueue.length) runSendQueue();
  });
  return sendRunner;
}

safeSendLoginState(false);
let automaticPairingRunning = false;
// 0.7.2：取消弹窗手工输入/发送凭据，客户连接统一由软件发起并自动完成。
// 0.7.1：所有本机请求改由扩展 Service Worker 代发，避免 content script
// 被 Chrome 同源与本地网络访问策略拦截成“软件未运行”。
// 0.7.0：结果页由当前已配对 Profile 主动领取，确保落到同一 Suno 账号。
// 0.6.2：只上报 chrome / edge 枚举，确保完成页回到本次登录使用的浏览器。
// 0.6.1：报到不透明扩展实例标识，让软件及时提示新旧助手同时运行。
// 0.6.0：软件打开的 Suno 页会携带一次性 fragment，并先向本机报到助手版本。
// 已安装助手时无需客户手动复制配对码；如尚未登录，
// 在凭据有效期内每 4 秒重试，登录完成后自动回传。
async function startAutomaticPairing() {
  if (!contentCurrent()) return;
  await rememberPendingPairFromHash();
  if (!contentCurrent()) return;
  schedulePairTicketScrub();
  if (automaticPairingRunning) return;
  automaticPairingRunning = true;
  const run = async () => {
    const pending = await pendingPairState();
    if (!contentCurrent()) { automaticPairingRunning = false; return; }
    if (!pending) {
      automaticPairingRunning = false;
      return;
    }
    const result = await safeSendLoginState(true, pending.ticket, pending);
    if (result && result.ok) {
      await clearPendingPair(pending);
      // T1 在途时可能又收到 T2。只能清掉本次 T1，并重新读取当前票据，
      // 不能让 hashchange 因 running=true 被合并后就永久失去接续机会。
      setTimeout(run, 350);
      return;
    }
    const reason = String((result && result.reason) || "");
    if (["pairing-expired", "pairing-code-invalid", "pairing-locked", "account-conflict", "paired-account-conflict"].includes(reason)) {
      await clearPendingPair(pending);
      setTimeout(run, 350);
      return;
    }
    setTimeout(run, 4000);
  };
  setTimeout(run, 350);
}
startAutomaticPairing().catch(() => { automaticPairingRunning = false; });
setTimeout(() => safeOpenRequestedProject(), 700);
// 0.7.0：结果页由完成配对的这个浏览器 Profile 主动领取并跳转，避免同一台
// Mac 有多个 Chrome 用户时，系统只按“Chrome”打开却落到另一个 Suno 账号。
setTimeout(() => pollResultAction(), 500);
setTimeout(() => restoreStemPanel(), 1200);
setTimeout(() => restoreStemPanel(), 4500);
// 长轮询占用期间 resultActionPolling 会直接挡住定时回调；请求结束后的空档
// 最多约 1 秒，确保 App 的短等待窗口内能被准确 Profile 领取，同时实际
// 空请求仍只有约每 20 秒一次。
setInterval(() => pollResultAction(), 1000);
window.addEventListener("hashchange", () => {
  if (!contentCurrent()) return;
  projectOpenTask = null;
  setTimeout(() => safeOpenRequestedProject(), 150);
  startAutomaticPairing().catch(() => { automaticPairingRunning = false; });
});
// 仅已配对的浏览器 Profile 定期续期。聚焦/切回页面不再触发发送，
// 避免同一台 Mac 上的其它 Chrome Profile 抢写当前账号。
// 每 30 秒只在本地检查 exp；长寿命状态仍最多每 10 分钟同步一次。
// 即将过期时才抓取新状态，401 则由本机命令即时触发，所有发送仍走单队列。
setInterval(() => {
  const now = Date.now();
  const current = sessionClaims(lastToken, 0);
  if (now - lastRefreshAttemptAt < 30000) return;
  if (current && current.exp * 1000 - now > 90000 && now - lastSentAt < 10 * 60 * 1000) return;
  lastRefreshAttemptAt = now;
  // Only bridgeIdentity-approved profiles can send; no focus/visibility trigger.
  safeSendLoginState(true);
}, 30000);
})();
