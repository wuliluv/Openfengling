// 实时只读检测；配对及更换账号仍必须在 App 中发起。
const statusEl = document.getElementById("status");
const refreshBtn = document.getElementById("refresh");
let checking = false;

function setStatus(text, tone) {
  if (!statusEl) return;
  statusEl.textContent = text;
  statusEl.style.color = tone === "ok" ? "#0f766e" : tone === "warn" ? "#b45309" : "#334155";
}

async function refreshPairState() {
  if (checking) return;
  checking = true;
  if (refreshBtn) refreshBtn.disabled = true;
  setStatus("正在检测本机风聆连接，请稍候…");
  let timeout;
  try {
    const result = await Promise.race([
      chrome.runtime.sendMessage({type: "FENGLING_HELPER_HEALTH"}),
      new Promise(resolve => { timeout = setTimeout(() => resolve({reason: "local-offline"}), 5000); })
    ]);
    if (result && result.updatePending) {
      setStatus("登录助手有更新等待生效。请先完成当前操作并保存网页内容，再关闭所有 Suno 标签；助手会在空闲时更新，无需强退 Chrome。更新后回软件点“Google 登录”。", "warn");
    } else if (result && result.connected) {
      setStatus("已连接本机风聆Studio，登录状态有效。切换账号请先在软件里点“更换 Suno 账号”。", "ok");
    } else if (result && result.reason === "local-offline") {
      setStatus("未能连接本机风聆Studio。请先打开软件，再点“重新检测连接状态”；仍失败时回软件点“Google 登录”。", "warn");
    } else if (result && result.reason === "login-expired") {
      setStatus("已找到风聆Studio，但 Suno 登录已过期或即将过期。请打开 Suno 网页完成登录，再回软件重新连接。", "warn");
    } else {
      setStatus("当前浏览器尚未与这份风聆Studio建立有效连接。请回软件点“Google 登录”，在自动打开的页面登录。", "warn");
    }
  } catch (_) {
    setStatus("检测未完成，请重新打开登录助手；仍失败时回风聆Studio点“Google 登录”。", "warn");
  } finally {
    clearTimeout(timeout);
    checking = false;
    if (refreshBtn) refreshBtn.disabled = false;
  }
}

if (refreshBtn) refreshBtn.addEventListener("click", () => {
  setStatus("正在检测...");
  Promise.resolve(refreshPairState()).catch(() => {
    setStatus("暂时无法读取状态，请回到风聆Studio重新点“Google 登录”。", "warn");
  });
});

refreshPairState();
