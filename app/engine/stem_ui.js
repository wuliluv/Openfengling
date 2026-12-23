(() => {
  'use strict';
  const panel = document.getElementById('tabStems');
  if (!panel) return;
  const token = document.querySelector('meta[name="fengling-stem-token"]').content;
  const loadState = document.getElementById('stemLoadState');
  const cooldown = document.getElementById('stemCooldown');
  const submitCooldown = document.getElementById('stemSubmitCooldown');
  // 醒目的"下一首倒计时"卡片：大号数字 + 逐秒缩短的条；完整句子仍由上面的状态行给读屏。
  const nextCard = document.getElementById('stemNextCard');
  const nextTime = document.getElementById('stemNextTime');
  const nextLabel = document.getElementById('stemNextLabel');
  const nextNote = document.getElementById('stemNextNote');
  const nextBar = document.getElementById('stemNextBar');
  let nextTotal = 0;
  const workspaceContent = document.getElementById('stemWorkspaceContent');
  const saveState = document.getElementById('stemSaveState');
  const format = document.getElementById('stemFormat');
  let links = Array.from(panel.querySelectorAll('[data-stem-download]'));
  let audios = Array.from(panel.querySelectorAll('audio'));
  const pairLinks = links.slice(), pairAudios = audios.slice();
  const mode = document.getElementById('stemMode');
  const multiTracks = document.getElementById('stemMultiTracks');
  let checks = [];
  let busy = false;
  const form = document.getElementById('stemJobForm');
  const startButton = document.getElementById('stemStart');
  const startHint = document.getElementById('stemStartHint');
  const refreshButton = document.getElementById('stemRefresh');
  const pauseButton = document.getElementById('stemPause');
  const consent = document.getElementById('stemCostConfirmed');
  const songInput = document.getElementById('stemSongUrl');
  const support = document.getElementById('stemSupport');
  const supportText = document.getElementById('stemSupportText');
  const copySupport = document.getElementById('stemCopySupport');
  const copyState = document.getElementById('stemCopyState');
  const taskTools = document.getElementById('stemTaskTools');
  const newButton = document.getElementById('stemNew');
  const taskRefresh = document.getElementById('stemTaskRefresh');
  const history = document.getElementById('stemHistory');
  const exportCheck = document.getElementById('stemExportCheck');
  const pairRemove = document.getElementById('stemPairRemove');
  const pairExtract = document.getElementById('stemPairExtract');
  const webPanel = document.getElementById('stemWebHandoff');
  const webPrepare = document.getElementById('stemWebPrepare');
  const webAutoConfirmed = document.getElementById('stemWebAutoConfirmed');
  const webConfirmRow = document.getElementById('stemWebConfirmRow');
  const webCheck = document.getElementById('stemWebCheck');
  const webState = document.getElementById('stemWebState');
  const webBanksPanel = document.getElementById('stemWebBanks');
  const webBank = document.getElementById('stemWebBank');
  const webImport = document.getElementById('stemWebImport');
  let webBusy = false, webSequence = 0, webTimer = null, webBanksTask = null;
  let webBanks = [], webMessage = '', webUncertain = false;
  const handledWebChecks = new Set();
  let requestedSelection = null;
  const moreTracks = document.getElementById('stemMoreTracks');
  const moreTrackList = document.getElementById('stemMoreTrackList');
  const moreTracksSummary = document.getElementById('stemMoreTracksSummary');
  // 扣费请求的回执丢失时，必须让客户看到"重新检测状态"，直到一次成功的只读查询对上账。
  let replyLost = false;
  function closeConfirmation() {
    // 换了歌或任务状态变化，积分确认必须重新勾一次。
    if (consent) consent.checked = false;
  }
  function reviewKey(value) {
    return JSON.stringify([value && value.currentTaskId,
      (value && value.history || []).filter(item => item.pendingReview).map(item => [item.id, item.state])]);
  }
  const PROGRESS_STAGES = {validating: 0, initializing: 0, uploading: 0, finishing: 0, processing: 0, creating_clip: 0, clip_ready: 0, submitting: 1, pending: 1, preparing: 2};
  // 每个阶段占进度条的一段。条子的位置只由三样真实数据决定：后端给的阶段、账本里的
  // 提交时间、工作区报告的已取回条数；不读取任何上游给的百分比。分轨阶段按已等待
  // 时间缓慢逼近该段终点但永远到不了，只有后端真的进入下一阶段才会越过。
  const PROGRESS_WINDOWS = [[0.03, 0.1], [0.1, 0.75], [0.75, 0.96]];
  let progressFloor = {task: undefined, value: 0};
  function progressStage() {
    if (!latest || latest.state === 'ready') return undefined;
    // Windows 重开软件后只在本机校验已完成的音轨：不是 Suno 在分轨，也没有在查询云端。
    if (latest.localRestore === true) return 2;
    if (latest.state === 'pending' && latest.webHandoffAdopted) return 2;
    if (latest.webHandoffPending) return latest.webSubmission === 'submitted' ? 1 : 0;
    if (latest.state in PROGRESS_STAGES) return PROGRESS_STAGES[latest.state];
    if (latest.busy || latest.autoQuery) return ['paused', 'unknown'].includes(latest.state) ? 1 : 0;
    return undefined;
  }
  function submittedAtSeconds() {
    const own = Number(latest && latest.submittedAt);
    if (Number.isFinite(own) && own > 0) return own;
    const web = Number(latest && latest.webHandoff && latest.webHandoff.submittedAt);
    return Number.isFinite(web) && web > 0 ? web : 0;
  }
  function renderProgress() {
    const progress = document.getElementById('stemProgress');
    if (!progress || !latest) return;
    const step = taskActive() ? progressStage() : undefined; // 等客户操作的任务不显示进度
    progress.hidden = step === undefined;
    if (progress.hidden) return;
    let fraction = 0, detail;
    if (step === 1) {
      const started = submittedAtSeconds();
      const waited = started ? Math.max(0, Math.floor(Date.now() / 1000 - started)) : 0;
      fraction = started ? 1 - Math.exp(-waited / 150) : 0;
      detail = !started ? '一般需要几分钟'
        : '已等待 ' + mmss(waited) + (waited >= 480 ? ' · 比平时久一些，任务已保留并在自动查询，不会重复扣积分' : ' · 一般需要几分钟');
    } else if (step === 2) {
      const done = latest.retrievedTracks, total = latest.totalTracks;
      const counted = Number.isInteger(done) && Number.isInteger(total) && total > 0 && done >= 0 && done <= total;
      if (counted) fraction = done / total;
      if (latest.localRestore === true) detail = '正在校验本机音轨' + (counted ? ' ' + done + '/' + total : '') + '（不连接 Suno、不重新分离）';
      else detail = counted ? '已取回 ' + done + '/' + total + ' 条' : '请稍候，不会重新分离';
    } else detail = latest.webHandoffPending ? '等待官网提交确认' : '正在核对歌曲';
    if (latest.retryingResultRead) {
      detail = '连接中断，' + mmss(remaining('queryCooldownSeconds')) + ' 后自动查询原任务（'
        + latest.retryingResultRead + '/2）。不会重新分轨。';
    }
    const [low, high] = PROGRESS_WINDOWS[step];
    let value = low + (high - low) * Math.min(Math.max(fraction, 0), 0.97);
    // 同一个任务内不倒退；若阶段真的回退（例如查询发现仍未完成），以该阶段终点为上限。
    if (progressFloor.task === viewTaskId) value = Math.max(value, Math.min(progressFloor.value, high));
    progressFloor = {task: viewTaskId, value};
    const bar = document.getElementById('stemProgressBar');
    bar.max = 1; bar.value = Math.round(value * 1000) / 1000;
    document.getElementById('stemProgressTitle').textContent = latest.localRestore === true ? '正在打开本机已完成的音轨'
      : latest.retryingResultRead ? '等待恢复连接'
      : step === 0 && latest.webHandoffPending ? '正在准备官网分轨' : ['正在准备歌曲', 'Suno 正在分轨', '正在取回并校验音轨'][step];
    const percent = document.getElementById('stemProgressPercent');
    if (percent) percent.textContent = Math.round(value * 100) + '%'; // 与进度条同一个数，不另算
    document.getElementById('stemProgressDetail').textContent = detail;
    panel.querySelectorAll('.stem-progress-steps li').forEach((item, index) => {
      if (index === step) item.setAttribute('aria-current', 'step');
      else item.removeAttribute('aria-current');
    });
  }
  if (copySupport) copySupport.addEventListener('click', async () => {
    const text = supportText.value;
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
      copyState.textContent = '已复制，请粘贴给客服。';
    } catch (_) {
      supportText.focus();
      supportText.select();
      copyState.textContent = '自动复制不可用，已选中文字，请按 ' + (typeof navigator !== 'undefined' && /Windows/i.test(navigator.userAgent || '') ? 'Ctrl+C' : 'Command+C') + ' 复制。';
    }
  });
  let jobBusy = false, timer = null, latest = null, audioLoaded = false, viewTaskId = null;
  let exportTimer = null, exportId = null, exportQueryBusy = false;
  let settleTimer = null, settleEpoch = 0;
  function stopExportSettlement() {
    ++settleEpoch;
    if (settleTimer !== null) window.clearTimeout(settleTimer);
    settleTimer = null;
  }
  function settleExport() {
    stopExportSettlement();
    const epoch = settleEpoch, task = viewTaskId;
    let remaining = 60;
    const check = async () => {
      settleTimer = null;
      if (epoch !== settleEpoch || task !== viewTaskId) return;
      const ok = await load();
      if (epoch !== settleEpoch || task !== viewTaskId) return;
      if (ok && latest && !latest.exportBusy) return;
      if (--remaining > 0) settleTimer = window.setTimeout(check, 1000);
      else saveState.textContent += ' 暂未确认文件处理已结束，请点“重新检测状态”；已有结果保留，不会重新分轨。';
    };
    check();
  }
  let statusSequence = 0, panelRefreshPending = false;
  let cooldownTimer = null, cooldownReadAt = 0;
  const remaining = key => Math.max(0, Math.ceil(Number(latest && latest[key] || 0) - (Date.now() - cooldownReadAt) / 1000));
  const mmss = seconds => String(Math.floor(seconds / 60)).padStart(2, '0') + ':' + String(seconds % 60).padStart(2, '0');
  const cooling = () => remaining('submitCooldownSeconds') > 0 || remaining('rateLimitSeconds') > 0;
  // 锁跟随任务的真实状态，不跟提交冷却计时器：2.7.2 及以前倒计时一到遮罩就撤掉，
  // 而任务可能仍在 Suno 处理，客户恰好在这时开始乱点。ready 表示后端已取回并校验音轨。
  // 不能只看状态名：重启后停在本地阶段（如 processing）、等客户点"继续"的任务
  // （canResume）并没有在跑，锁住它就再也恢复不了。本地阶段只在后台真的在跑时算进行中；
  // 已提交给 Suno 的任务（submitting / pending）以及因限流暂停、会自动继续查询的任务
  // （autoQuery）不论本机忙不忙都算。
  const UPSTREAM_STATES = ['submitting', 'pending'];
  const handoffPhase = result => result?.webHandoff?.state || 'none';
  const handoffNeedsAttention = phase => ['expired', 'none', 'delivery_unconfirmed', 'submission_not_started'].includes(phase);
  const manualWebHandoff = () => latest?.webHandoffManualOnly === true || latest?.webHandoffCanAutoSubmit === false;
  // Windows：风聆自己只提交一次；官网上手动再点 Extract 会另扣一次积分，日志看不见。
  const windowsWebHandoff = () => latest?.webHandoffWindows === true;
  const focusExisting = () => windowsWebHandoff() && latest.webHandoffPending === true
    && ['submit_starting', 'verification_required'].includes(handoffPhase(latest));
  const originalBrowser = () => ['Edge', 'Chrome'].includes(latest.webHandoffBrowser)
    ? latest.webHandoffBrowser : '浏览器';
  let focusHint = '';
  const NO_MANUAL_EXTRACT = '请勿在 Suno 官网手动点 Extract，以免重复扣积分。';
  // 此时“重新打开 Suno 页面”仍可点，重开会让助手再点一次 Extract；手动点过的只能读结果。
  const MANUAL_EXTRACT_DONE = '如果你已经手动点过 Extract，请点“重新读取结果”，不要点“重新打开 Suno 页面”。';
  function webHandoffInFlight() {
    if (!webEligible() || !latest.webHandoffPending) return false;
    const phase = handoffPhase(latest);
    if (latest.webSubmission === 'submitted') return ['queued', 'opened', 'submitted', 'check_requested'].includes(phase);
    return !manualWebHandoff() && latest.webSubmission === 'authorized' && ['queued', 'opened'].includes(phase);
  }
  const taskActive = () => !!latest && latest.state !== 'ready' && latest.canResume !== true
    && (latest.webHandoffPending ? webHandoffInFlight()
      : latest.busy === true || latest.autoQuery === true || UPSTREAM_STATES.includes(latest.state));
  // An expired command stops progress, but the original task still owns the workspace.
  const workspaceBlocked = () => taskActive() || latest?.webHandoffPending === true;
  // Capture guard covers older WebKit versions without native inert support.
  if (workspaceContent) ['click', 'keydown', 'submit', 'change'].forEach(type => workspaceContent.addEventListener(type, event => {
    if (workspaceBlocked()) { event.preventDefault(); event.stopImmediatePropagation(); }
  }, true));
  function renderCooldown() {
    if (!latest) return;
    const submit = remaining('submitCooldownSeconds'), query = remaining('queryCooldownSeconds');
    const limited = remaining('rateLimitSeconds');
    const active = taskActive();
    if (workspaceContent) {
      const blocked = workspaceBlocked();
      workspaceContent.inert = blocked;
      workspaceContent.setAttribute('aria-disabled', String(blocked));
    }
    if (submitCooldown) {
      const waitingWeb = windowsWebHandoff() && latest.webHandoffPending === true;
      submitCooldown.hidden = active || !submit || waitingWeb;
      // 不显示时也不留"还有 00:00"这种文字，读屏和无障碍树里同样干净。
      submitCooldown.textContent = !submit ? '' : (latest.state === 'ready' ? '下一首可在 ' + mmss(submit) + ' 后开始' : '距离下次可以开始分轨还有 ' + mmss(submit))
        + (limited ? '（Suno 限流保护）' : '（每次提交间隔 3 分钟）') + '，到时不会自动提交。';
      if (nextCard) {
        nextCard.hidden = submitCooldown.hidden;
        nextTotal = nextCard.hidden ? 0 : Math.max(nextTotal, submit, limited ? 0 : 180); // 条子按整段间隔算比例
        if (!nextCard.hidden) {
          if (nextTime) nextTime.textContent = mmss(submit);
          if (nextLabel) nextLabel.textContent = latest.state === 'ready' ? '后可以分下一首' : '后可以开始分轨';
          if (nextNote) nextNote.textContent = (limited ? 'Suno 限流保护中' : '每次提交间隔 3 分钟') + '，到时不会自动提交。';
          if (nextBar && nextBar.style) nextBar.style.width = Math.round(submit / nextTotal * 1000) / 10 + '%';
        }
      }
    }
    if (!cooldown) return;
    const lines = [];
    if (limited && windowsWebHandoff() && latest.stage === 'materialize' && !latest.autoQuery && !latest.localRestore) {
      lines.push('下载限流保护中，' + mmss(Math.max(limited, query)) + ' 后可点“查询原任务”继续取回。');
    } else if (limited && latest.localRestore !== true && (active || latest.canQueryTask || latest.webHandoffPending)) lines.push('Suno 暂时限流，' + mmss(Math.max(limited, query)) + ' 后自动继续查询。暂未取回不等于失败，原任务已保留，不会重复扣积分。');
    else if (query && latest.canQueryTask && !latest.autoQuery) lines.push('暂未取回不等于失败，原任务已保留。' + mmss(query) + ' 后可以查询原任务，请勿重复分轨。');
    cooldown.textContent = lines.join('\n');
    cooldown.hidden = !lines.length;
  }
  function startCooldownClock() {
    if (cooldownTimer !== null) window.clearTimeout(cooldownTimer);
    cooldownTimer = null;
    renderCooldown();
    const counting = !!latest && ['submitCooldownSeconds', 'queryCooldownSeconds'].some(k => remaining(k));
    const waitingForRead = windowsWebHandoff() && remaining('queryCooldownSeconds') > 0;
    // 进行中的任务也让这个时钟继续走，用来刷新"已等待多久"；不另起计时器。
    if (!cooldown || !latest || !(counting || taskActive())) return;
    cooldownTimer = window.setTimeout(async () => {
      cooldownTimer = null;
      renderCooldown();
      renderProgress();
      // A local countdown never submits a song. Reconcile buttons only by GET.
      const stillCounting = ['submitCooldownSeconds', 'queryCooldownSeconds'].some(k => remaining(k));
      const readAvailable = waitingForRead && !remaining('queryCooldownSeconds');
      if (((counting && !stillCounting) || readAvailable) && !jobBusy && !webBusy && !busy) await load();
      else startCooldownClock();
    }, 1000);
  }
  function scheduleQuery() {
    if (timer !== null) window.clearTimeout(timer);
    timer = null;
    if (!latest || !(latest.autoQuery || latest.state === 'pending') || latest.busy) return;
    // One scheduler for sync and async completion; observing local work must
    // never bypass the minimum upstream interval. Backend remains authoritative.
    timer = window.setTimeout(async () => {
      timer = null;
      if (jobBusy || webBusy || busy) { scheduleQuery(); return; }
      if (await load()) {
        if (latest.canRefresh && (latest.autoQuery || latest.state === 'pending')) action('refresh');
        else scheduleQuery();
      }
    }, Math.max(15000, remaining('queryCooldownSeconds') * 1000));
  }
  // 进度卡里告诉客户"可以先去上传或下载"，所以离开分轨页后也要看得到：处理中在标签上
  // 显示"处理中"；在别的页面期间完成，显示"已完成"，回到分轨页即清除。只改显示，不发请求。
  const stemTab = Array.from(document.querySelectorAll('.tab-btn')).find(button => button.dataset && button.dataset.tab === 'tabStems');
  let tabWasActive = false;
  function renderTabBadge() {
    if (!stemTab || !stemTab.dataset) return;
    const active = taskActive();
    const viewing = !!(stemTab.classList && stemTab.classList.contains('active'));
    if (active) stemTab.dataset.stemState = 'working';
    else if (tabWasActive && latest && latest.state === 'ready' && !viewing) stemTab.dataset.stemState = 'done';
    else if (stemTab.dataset.stemState === 'working' || viewing) delete stemTab.dataset.stemState;
    tabWasActive = active;
  }
  function controls() {
    renderTabBadge();
    const active = taskActive();
    const actionBusy = jobBusy || busy || webBusy || webUncertain || !!(latest && (latest.busy || latest.exportBusy));
    const locked = workspaceBlocked() || actionBusy;
    if (taskRefresh) taskRefresh.disabled = jobBusy || webBusy;
    if (newButton) {
      // 有一首歌在处理或已出结果时一直露出（2.7.2 起的位置和叫法）；还填链接时直接改链接即可。
      // 进行中的任务在冷却结束后可以先换（后端 canDefer，原任务保留），所以不受任务锁影响。
      const offered = !!(latest && (latest.canNew || latest.canDefer));
      const deferOnly = !!(latest && latest.canDefer && !latest.canNew);
      newButton.hidden = !(offered || taskActive() || (latest && latest.state === 'ready'));
      newButton.disabled = actionBusy || !offered || (deferOnly && cooling());
      newButton.textContent = deferOnly ? '换一首歌（这首保留）' : '换一首歌';
      newButton.title = offered ? '' : '这首正在处理。提交满 3 分钟后可以先换一首，这首会保留在记录里。';
    }
    if (history) history.disabled = locked || !latest || latest.canSelect === false || !Array.isArray(latest.history) || !latest.history.length;
    if (!form || !latest) return;
    const canEdit = latest.canEditSong === undefined ? latest.canSubmit : latest.canEditSong;
    // 一屏一件事：处理中只看进度卡，完成后只看结果；其余状态（含登录、读取失败）入口保持可见。
    form.hidden = active || latest.webHandoffPending === true || latest.state === 'ready';
    startButton.disabled = locked || cooling() || !(latest.canSubmit || latest.canResume) || !consent.checked;
    startButton.textContent = remaining('submitCooldownSeconds') && canEdit ? '请等待提交间隔结束' : latest.canResume ? (latest.resumeLabel || '继续检查原任务') : '开始分轨';
    // 按钮灰着要说明原因：链接填了、只差勾选确认时给一句提示。
    if (startHint) startHint.hidden = !((latest.canSubmit || latest.canResume) && canEdit && !locked && !cooling()
      && !consent.checked && (latest.canResume || songInput.value.trim()));
    // Status reconciliation is always read-only and remains available even
    // when a POST reply was lost and no receipt reached this page. 平时软件自动查询，
    // 只有真的需要人工核对时才露出这个按钮。
    // 本机校验已完成音轨时不连接 Suno，也就不露出查询入口，免得看起来像云端还在处理。
    const localCheck = latest.localRestore === true && !replyLost && !webUncertain;
    refreshButton.hidden = localCheck || !(replyLost || webUncertain
      || (['status_unavailable', 'unknown', 'paused', 'failed', 'login_required', 'account_required'].includes(latest.state)
        && !(latest.webHandoffPending === true && latest.state === 'unknown'))
      || ((latest.canQueryTask || latest.canRefresh) && !latest.autoQuery));
    refreshButton.disabled = jobBusy || webBusy;
    refreshButton.textContent = remaining('queryCooldownSeconds') && latest.canQueryTask ? '查看倒计时（不重复请求）' : latest.canRefresh ? '查询原任务' : '重新检测状态';
    pauseButton.disabled = jobBusy || busy || webBusy || !latest.canPause;
    pauseButton.hidden = !latest.canPause;
    songInput.disabled = locked || !canEdit;
    consent.disabled = jobBusy || busy || webBusy || webUncertain || !(latest.canSubmit || latest.canResume);
    if (mode) {
      mode.disabled = locked || !canEdit;
      mode.value = 'auto_split'; // New submissions always use the unified set.
    }
    renderProgress();
    renderWebHandoff();
    renderCooldown();
  }
  // Suno 要求这个账号先在官网验证、且助手可以代劳时，"开始分轨"直接交给已配对浏览器里的
  // 官网页面提交。表单里的确认已经覆盖扣积分，不再弹第二个确认面板。
  function verificationRoute() {
    return webEligible() && latest.webHandoffPending !== true && latest.webHandoffAvailable === true;
  }
  function webEligible() {
    return !!(latest && latest.webHandoffEnabled === true && latest.state !== 'ready'
      && !['login_required', 'account_required', 'unavailable', 'status_unavailable'].includes(latest.state)
      && (latest.webHandoffPending === true || (!latest.busy && !['pending', 'preparing', 'submitting'].includes(latest.state)
        && (latest.upstreamCode === 'SUNO_VERIFICATION' || latest.errorCode === 'SUNO_VERIFICATION'))));
  }
  function clearWebHandoff() {
    ++webSequence;
    if (webTimer !== null) { window.clearTimeout(webTimer); webTimer = null; }
    webBanks = []; webBanksTask = null; webMessage = ''; webUncertain = false;
    handledWebChecks.clear();
    if (webBank) { webBank.replaceChildren(); webBank.value = ''; }
  }
  function pendingWebMessage(phase, needsConfirm, oldHelperHint) {
    if (handoffNeedsAttention(phase)) {
      const reason = {
        expired: '官网协作已过期。',
        none: '当前没有运行中的官网协作。',
        delivery_unconfirmed: '登录助手尚未确认接到任务。请检查已配对的浏览器和 Suno 页面，或关闭旧协作提示后重新打开。',
        submission_not_started: '登录助手已接到任务，但一直没有确认开始提交。请检查这首歌的官网分轨菜单。',
      }[phase];
      if (latest.webSubmission === 'authorized' && !manualWebHandoff() && windowsWebHandoff()) {
        return reason + '助手尚未开始提交。如果你已在 Suno 官网手动点过 Extract，请点“重新读取结果”读取官网结果，'
          + '不要再点“继续官网提交原任务”，以免重复扣积分；确认没有点过，才继续官网提交原任务。';
      }
      if (latest.webSubmission === 'authorized' && !manualWebHandoff()) return reason + '助手尚未开始提交。可继续官网提交原任务。';
      if (latest.webSubmission === 'submitted') return reason + 'Suno 已收到原任务，请读取官网结果。';
      return reason + '提交结果待核对。请先读取官网结果，避免重复分轨。';
    }
    if (phase === 'verification_required') return 'Suno 正在等待网页验证。请在已打开的 Suno 页面完成验证。';
    if (latest.webSubmission === 'submitted') return 'Suno 已收到分轨请求，正在等待原任务结果。';
    if (['started', 'verification', 'failed'].includes(latest.webSubmission)) {
      return '暂未确认 Suno 是否收到分轨请求。请在官网核对原任务。';
    }
    if (manualWebHandoff()) return phase === 'queued' ? '正在等登录助手打开 Suno 歌曲页面。'
      : '请在 Suno 官网确认这首歌是否已经分轨。若尚未提交，可在官网完成一次；之后在风聆读取结果。';
    if (oldHelperHint) return oldHelperHint;
    if (needsConfirm) return '这首歌在等官网分轨。勾选确认后可继续官网提交。';
    if (windowsWebHandoff() && latest.webSubmission === 'authorized') {
      if (phase === 'queued') {
        return (latest.webHandoff?.warmup === true
          ? '正在打开这首歌的 Suno 页面，页面就绪后风聆会自动提交一次分轨；官网页面可能会先停一会儿，不用操作。'
          : '正在等登录助手打开 Suno 歌曲页面，风聆会自动提交一次分轨。') + NO_MANUAL_EXTRACT + MANUAL_EXTRACT_DONE;
      }
      if (phase === 'opened') {
        return '登录助手已接到任务，风聆会自动提交一次分轨。' + NO_MANUAL_EXTRACT + MANUAL_EXTRACT_DONE + '如出现网页验证，请在官网完成。';
      }
    }
    if (phase === 'queued') return '正在等登录助手打开 Suno 歌曲页面。';
    if (phase === 'opened') return '登录助手已接到任务，正在准备官网提交。如出现网页验证，请在官网完成。';
    return '可读取官网结果，确认原任务是否完成。';
  }
  function renderWebHandoff() {
    if (!webPanel) return;
    const pending = !!(latest && latest.webHandoffPending === true);
    // 2.8.1：Suno 11 月改版后，0.7.5 及更早的登录助手认不出新菜单，只能手动点分轨。
    const oldHelperHint = latest && latest.webHelperUiOutdated === true
      ? '登录助手版本较旧。可打开 Suno 歌曲菜单，选择 Edit → Get stems / MIDI。先核对已有结果，确认尚未提交时再点一次 Extract，完成后回风聆取回。'
      : '';
    // 助手能代劳时入口就是上面的"开始分轨"，这里只在有进展或有问题要说时出现。
    webPanel.hidden = !webEligible() || (verificationRoute() && !webMessage && !webUncertain && !oldHelperHint);
    const locked = webPanel.hidden || jobBusy || busy || webBusy || webUncertain || !!(latest && (latest.busy || latest.exportBusy));
    const alreadyAuthorized = pending && latest.webSubmission && latest.webSubmission !== 'manual';
    // 只有旧版本留下、没授权自动提交的协作任务，重新打开前才需要单独确认一次扣积分。
    const needsConfirm = pending && !alreadyAuthorized && !manualWebHandoff();
    const phase = handoffPhase(latest);
    if (webConfirmRow) webConfirmRow.hidden = !needsConfirm;
    webPrepare.hidden = !pending;
    webPrepare.disabled = locked || !pending || latest.webHandoffAvailable !== true || (needsConfirm && (remaining('submitCooldownSeconds') > 0 || !(webAutoConfirmed && webAutoConfirmed.checked)));
    webPrepare.textContent = !alreadyAuthorized ? '重新打开 Suno 页面'
      : latest.webSubmission !== 'authorized' ? '打开官网核对原任务'
      : !manualWebHandoff() && handoffNeedsAttention(phase) ? '继续官网提交原任务' : '重新打开 Suno 页面';
    if (focusExisting()) {
      webPrepare.textContent = '切回 ' + originalBrowser() + ' 的 Suno 窗口';
      webPrepare.disabled = webPanel.hidden;
    } else focusHint = '';
    if (webAutoConfirmed) webAutoConfirmed.disabled = locked || !needsConfirm;
    webCheck.hidden = !pending;
    webCheck.disabled = locked || !pending || !viewTaskId || remaining('queryCooldownSeconds') > 0;
    const hasBanks = pending && webBanksTask === viewTaskId && webBanks.length > 0;
    webBanksPanel.hidden = !hasBanks;
    webBank.disabled = locked || !hasBanks;
    webImport.disabled = locked || !hasBanks || remaining('rateLimitSeconds') > 0 || !webBanks.some(bank => bank.bankId === webBank.value);
    const helperHint = latest && latest.webHandoffAvailable !== true
      ? latest.webHandoffHelperMessage || '网页分轨协作尚未确认，请保持已配对浏览器的 Suno 页面打开并重新检测；版本与更新说明见“自检与客服”。' : '';
    const message = webMessage || (pending
      ? [pendingWebMessage(phase, needsConfirm, oldHelperHint), helperHint].filter(Boolean).join(' ')
      : helperHint || 'Suno 要求这个账号先在官网验证一次。点“开始分轨”会打开官网分轨。');
    webState.textContent = pending && handoffNeedsAttention(phase) && remaining('queryCooldownSeconds')
      ? message + ' 查询间隔结束后可以读取官网结果。' : message;
    if (windowsWebHandoff() && !pending) webState.setAttribute('data-verification', 'false');
    if (windowsWebHandoff() && pending) {
      const verification = phase === 'verification_required' && !hasBanks && !webUncertain;
      const emptyResult = viewTaskId && webBanksTask === viewTaskId && !hasBanks && !webBusy && !webUncertain;
      webState.setAttribute('data-verification', verification ? 'true' : 'false');
      if (focusExisting() && !hasBanks && !webUncertain) {
        const guide = verification
          ? '请查看 ' + originalBrowser() + ' 原来的 Suno 标签页，如有真人验证请完成。'
          : '正在等待官网结果。请查看 ' + originalBrowser() + ' 原来的 Suno 标签页，如有验证请完成。';
        webState.textContent = guide + NO_MANUAL_EXTRACT + focusHint
          + (!emptyResult && webMessage && !webBusy ? ' ' + webMessage : '');
      }
      if (emptyResult && ['started', 'verification', 'failed'].includes(latest.webSubmission)) {
        webState.textContent += ' 已连接官网，暂未找到本次可取回的完整音轨。'
          + '验证框关闭不代表提交成功。若出现红色提示，请记下内容并核对官网任务和积分，稍后点“重新读取结果”，不要重复分轨。';
      }
      const delay = remaining('submitCooldownSeconds');
      if (delay) webState.textContent += ' 下一首可在 ' + mmss(delay) + ' 后开始，不影响本首取回。';
    }
    if (webPanel.hidden && webTimer !== null) { window.clearTimeout(webTimer); webTimer = null; }
  }
  function scheduleWebStatus() {
    if (!webEligible() || !latest.webHandoffPending || webTimer !== null) return;
    webTimer = window.setTimeout(async () => {
      webTimer = null;
      if (webBusy || jobBusy || busy) { scheduleWebStatus(); return; }
      if (await load()) scheduleWebStatus();
    }, 3000);
  }
  function webContextMatches(sequence, taskId) {
    return sequence === webSequence && webEligible() && viewTaskId === taskId;
  }
  function webOptions(payload) {
    return {method: 'POST', headers: {'X-Fengling-Stem-Token': token, 'Content-Type': 'application/json'}, body: JSON.stringify(payload)};
  }
  function webFailure(message) {
    webMessage = message;
    webBanks = []; webBanksTask = null;
    if (webBank) { webBank.replaceChildren(); webBank.value = ''; }
  }
  async function prepareWebHandoff() {
    if (!webPrepare || webPrepare.disabled) return;
    if (focusExisting()) {
      const task = viewTaskId;
      let focused = false;
      try { focused = await window.pywebview?.api?.focus_suno_window?.(); } catch (_) {}
      if (task === viewTaskId && focusExisting()) {
        focusHint = focused ? '' : ' 请按 Alt+Tab 切回原浏览器，找到这首歌的标签页。';
        renderWebHandoff();
      }
      return;
    }
    if (webBusy) return;
    await startWebHandoff(!!((webAutoConfirmed && webAutoConfirmed.checked)
      || (latest.webHandoffPending && (manualWebHandoff() || (latest.webSubmission && latest.webSubmission !== 'manual')))));
  }
  async function startWebHandoff(confirmed) {
    if (webBusy || !latest) return;
    const taskId = viewTaskId, sequence = ++webSequence;
    const selectedMode = latest.webHandoffPending ? latest.mode : mode.value;
    const url = latest.webHandoffPending || latest.webSourceId ? '' : songInput.value.trim();
    if (!url && !latest.webSourceId && !latest.webHandoffPending) {
      webMessage = '请粘贴原 Suno 歌曲链接。'; renderWebHandoff(); return;
    }
    ++statusSequence; webBusy = true; closeConfirmation();
    const manual = manualWebHandoff();
    webFailure(latest.webHandoffPending ? '正在重新打开 Suno 页面，请勿重复点击……'
      : manual ? 'Suno 要求这个账号在官网验证，正在打开歌曲页面……'
      : 'Suno 要求这个账号在官网验证，正在转到浏览器自动提交，请勿重复点击……'); controls();
    try {
      const {response, result} = await request('/api/stems/web/prepare', webOptions({url, mode: selectedMode,
        reopen: latest.webHandoffPending === true, taskId, confirmed, ...(manual ? {manual: true} : {})}));
      if (!webContextMatches(sequence, taskId)) return;
      if (!response.ok || !result.ok) {
        await load();
        if (viewTaskId === taskId && webEligible()) webMessage = result.message || '未能准备官网协作，请重新检测状态。';
        return;
      }
      if (typeof result.taskId !== 'string' || !result.taskId || result.mode !== selectedMode) throw new Error('invalid handoff');
      const reconciled = await load();
      if (!reconciled) throw new Error('unconfirmed handoff');
      if (viewTaskId !== result.taskId || !latest.webHandoffPending) {
        webFailure('当前账号或任务已变化，请重新检测状态；未自动发起分轨。'); return;
      }
      if (webAutoConfirmed) webAutoConfirmed.checked = false;
      webMessage = '';
      markOwnSubmission();
      scheduleWebStatus();
    } catch (_) {
      if (sequence !== webSequence && latest && latest.state !== 'status_unavailable') return;
      webUncertain = true;
      webMessage = '官网协作准备结果尚未确认。请先点“重新检测状态”，不要重复分离。';
    } finally { webBusy = false; controls(); }
  }
  async function readWebResults(checkKey = null) {
    if (!webCheck || webCheck.disabled || webBusy) return;
    const taskId = viewTaskId, sequence = ++webSequence;
    checkKey = checkKey || currentWebCheckKey();
    if (checkKey) handledWebChecks.add(checkKey);
    ++statusSequence; webBusy = true;
    webFailure('正在读取官网已完成的结果，不会重新分离……'); controls();
    try {
      const {response, result} = await request('/api/stems/web/results', webOptions({taskId}));
      if (!webContextMatches(sequence, taskId)) return;
      if (!response.ok || !result.ok) {
        await load();
        if (webContextMatches(sequence, taskId)) webFailure(result.message || '暂未读取到官网结果，请稍后重试；不会重新分离。');
        return;
      }
      if (result.taskId !== taskId || !Array.isArray(result.banks) || result.banks.length > 20) throw new Error('invalid results');
      // The browser login can change while the upstream read is in flight.
      // Reconcile native ownership again before presenting selectable results.
      if (!(await load()) || !webContextMatches(sequence, taskId) || !latest.webHandoffPending) return;
      const unique = new Set();
      for (const bank of result.banks) {
        if (!bank || typeof bank.bankId !== 'string' || !/^[0-9a-f]{64}$/.test(bank.bankId) || unique.has(bank.bankId)
          || bank.mode !== latest.mode || bank.count !== (bank.mode === 'auto_split' ? 12 : 2) || typeof bank.createdAt !== 'string') throw new Error('invalid bank');
        unique.add(bank.bankId);
      }
      // Windows：0.7.8 助手点过 Extract 后不会回报"已提交"，账本停在 started；
      // 用提交开始时间认出这次的结果，仍只自动取回唯一的一批。
      const windowsAnchor = windowsWebHandoff() && ['started', 'verification', 'submitted'].includes(latest.webSubmission);
      const startedAt = Number(latest.startedAt);
      const submittedAt = submittedAtSeconds()
        || (windowsAnchor && Number.isFinite(startedAt) && startedAt > 0 ? startedAt : 0);
      const known = !!submittedAt && (latest.webSubmission === 'submitted' || windowsAnchor);
      const fresh = submittedAt ? result.banks.filter(bank => {
        const created = Date.parse(bank.createdAt || '') / 1000;
        return Number.isFinite(created) && created >= submittedAt - 90;
      }) : [];
      // 知道这次的提交时间时，只列这次之后出现的结果；以前分过的旧结果不再摆出来让人误选。
      webBanks = known ? fresh : result.banks; webBanksTask = taskId; webBank.replaceChildren();
      const placeholder = document.createElement('option'); placeholder.value = ''; placeholder.textContent = '请选择一组结果'; webBank.append(placeholder);
      webBanks.forEach((bank, index) => {
        const option = document.createElement('option'); option.value = bank.bankId;
        const date = new Date(bank.createdAt);
        const time = bank.createdAt && Number.isFinite(date.getTime()) ? date.toLocaleString('zh-CN') : '时间未提供';
        option.textContent = '结果 ' + (index + 1) + ' · ' + bank.count + ' 条 · ' + time; webBank.append(option);
      });
      webBank.value = ''; // 认不出是"这次"的结果时，必须由用户自己选。
      // Suno 每次 Auto Split 同时生成两组 12 轨（同一时刻、同一次扣费），直接提交路径从 2.6.0 起
      // 固定取第一组。本次提交后出现的若是同一时刻的这一次分离，就按页序取第一组。
      const oneBatch = fresh.length > 0 && fresh.length <= 2 && fresh.every(bank => bank.createdAt === fresh[0].createdAt);
      const autoPick = oneBatch && (latest.webSubmission === 'submitted' || windowsAnchor);
      webMessage = autoPick ? '已找到这次的分轨结果，正在自动取回……'
        : fresh.length ? '官网上这次出现了多组结果，请在下面选一组后点“取回所选音轨”；不会再次扣积分。'
        : latest.webSubmission === 'submitted' && webHandoffInFlight() ? '官网仍在分轨，风聆会继续自动检测，不会再次提交。'
        : webBanks.length ? '已读取官网结果，请确认哪一组是这次的，再点“取回所选音轨”。'
        : '尚未确认官网接收或完成本次操作。原任务已保留，请勿重复点击分轨。';
      if (autoPick) {
        webBank.value = fresh[0].bankId;
        renderWebHandoff();
        window.setTimeout(importWebResult, 0);
      }
    } catch (_) {
      if (webContextMatches(sequence, taskId)) webFailure('暂时无法完整读取官网结果。请稍后再取回，不要重新分离。');
    } finally { webBusy = false; controls(); scheduleWebStatus(); }
  }
  async function importWebResult() {
    if (!webImport || webImport.disabled || webBusy) return;
    const taskId = viewTaskId, sequence = ++webSequence, bankId = webBank.value;
    ++statusSequence; webBusy = true; webMessage = '正在取回并校验所选音轨，请勿重复点击……'; controls();
    try {
      const {response, result} = await request('/api/stems/web/import', webOptions({taskId, bankId}));
      if (!webContextMatches(sequence, taskId)) return;
      const reconciled = await load();
      if (!reconciled) throw new Error('unconfirmed import');
      if (viewTaskId !== taskId) return;
      if (!response.ok || !result.ok) webFailure(result.message || '未能取回这组音轨，请重新读取官网结果。');
      else if (latest.webHandoffPending) throw new Error('inconsistent import');
      else if (latest.busy) timer = window.setTimeout(observeLocal, 1000);
      else scheduleQuery();
    } catch (_) {
      if (viewTaskId !== taskId) return;
      webUncertain = true;
      webFailure('音轨取回结果尚未确认。请先点“重新检测状态”，不要重新分离或重复取回。');
    } finally { webBusy = false; controls(); }
  }
  if (webPrepare) webPrepare.addEventListener('click', prepareWebHandoff);
  if (webAutoConfirmed) webAutoConfirmed.addEventListener('change', renderWebHandoff);
  if (webCheck) webCheck.addEventListener('click', () => readWebResults());
  if (webBank) webBank.addEventListener('change', renderWebHandoff);
  if (webImport) webImport.addEventListener('click', importWebResult);
  function currentWebCheckKey() {
    const handoff = latest && latest.webHandoff;
    return webEligible() && latest.webHandoffPending && handoff
      && ['check_requested', 'submit_starting', 'verification_required'].includes(handoff.state)
      && typeof handoff.generation === 'string' && /^[0-9a-f]{32}$/.test(handoff.generation)
      && Number.isSafeInteger(handoff.checkSequence) && handoff.checkSequence > 0
      ? viewTaskId + ':' + handoff.generation + ':' + handoff.checkSequence : null;
  }
  function reconcileWebHandoff() {
    scheduleWebStatus();
    const key = currentWebCheckKey();
    if (!key || handledWebChecks.has(key) || webBusy || jobBusy || busy) return;
    // This only reads results once per explicit helper check. A missing or
    // incomplete result is never permission to submit another separation.
    window.setTimeout(() => {
      if (currentWebCheckKey() === key && !handledWebChecks.has(key)) readWebResults(key);
    }, 0);
  }
  function resetView(clearInputs) {
    stopExportSettlement();
    audios.forEach(audio => { audio.pause(); audio.removeAttribute('src'); });
    audioLoaded = false;
    checks = [];
    document.getElementById('stemResults').hidden = true;
    if (multiTracks) multiTracks.replaceChildren();
    if (moreTrackList) moreTrackList.replaceChildren();
    if (moreTracks) { moreTracks.hidden = true; moreTracks.open = false; }
    links = pairLinks.slice(); audios = pairAudios.slice();
    if (clearInputs) {
      if (exportTimer !== null) { window.clearTimeout(exportTimer); exportTimer = null; }
      exportId = null;
      if (exportCheck) exportCheck.hidden = true;
      if (songInput) songInput.value = '';
      closeConfirmation();
      if (mode) mode.value = 'lead_vocal';
      format.value = 'mp3';
      saveState.textContent = '旧结果已保留在本机分离记录中。请粘贴 Suno 歌曲链接后开始；查看历史不会重新分离。';
    }
  }
  function renderHistory(result) {
    if (!history || !taskTools) return;
    taskTools.hidden = !('canNew' in result) && !Array.isArray(result.history);
    history.replaceChildren();
    const entries = Array.isArray(result.history) ? result.history : [];
    const labels = {ready: '可试听与下载', pending: '分离中', paused: '等待继续查询', prepared: '尚未提交', preparing: '准备音轨', unknown: '待检查', failed: '需处理', idle: '待开始', uploading: '上传中', processing: '处理中'};
    if (!entries.length || !entries.some(item => item.id === result.currentTaskId)) {
      const option = document.createElement('option'); option.value = ''; option.textContent = entries.length ? '当前：新歌曲' : '暂无分离记录'; history.append(option);
    }
    entries.forEach(item => {
      const option = document.createElement('option'); option.value = item.id;
      option.textContent = (item.label || '分离任务') + ' · ' + (item.pendingReview ? '已保留 · 待核对'
        : item.localRestore === true ? '正在校验本机音轨' : (labels[item.state] || '原任务'));
      history.append(option);
    });
    history.value = entries.some(item => item.id === result.currentTaskId) ? result.currentTaskId : '';
  }
  // 分轨完成提示音（#57）：只给本页面亲自提交（开始、继续、转官网自动提交）、并且一直看着它
  // 从处理中变成已完成的任务响一次。切换历史、重开软件后恢复的旧任务、失败都不响。
  const STEM_ACTIVE_STATES = new Set(['submitting', 'pending', 'preparing', 'paused', 'unknown']);
  const ownTasks = new Map(); // 任务号 -> 是否已看到它在处理中
  function markOwnSubmission() {
    if (typeof viewTaskId === 'string' && viewTaskId && latest && latest.currentTaskId === viewTaskId)
      ownTasks.set(viewTaskId, STEM_ACTIVE_STATES.has(latest.state));
  }
  function watchCompletion(result, taskChanged) {
    if (taskChanged) ownTasks.clear();
    const id = result.currentTaskId;
    if (typeof id !== 'string' || !ownTasks.has(id)) return;
    if (result.state === 'ready') {
      const watched = ownTasks.get(id);
      ownTasks.delete(id);
      const requestId = result.requestId;
      const sound = window.FenglingUploadSound;
      if (!watched || typeof requestId !== 'string' || !sound || typeof sound.stemReady !== 'function') return;
      void sound.stemReady(id + ':' + requestId, async () => {
        const {response, result: grant} = await request('/api/stems/sound-claim', {method: 'POST', headers: {
          'X-Fengling-Stem-Token': token, 'Content-Type': 'application/json'},
          body: JSON.stringify({taskId: id, requestId})}, 3000);
        return response.ok && grant && grant.ok === true && grant.granted === true;
      });
    } else if (result.state === 'failed') {
      ownTasks.delete(id);
    } else if (STEM_ACTIVE_STATES.has(result.state)) {
      ownTasks.set(id, true);
    }
  }
  async function request(url, options, timeout = 30000) {
    const controller = new AbortController();
    const timeoutId = window.setTimeout(() => controller.abort(), timeout);
    try {
      const response = await fetch(url, {...options, signal: controller.signal});
      const result = await response.json();
      return {response, result};
    } finally { window.clearTimeout(timeoutId); }
  }
  async function action(name, payload = {}) {
    if (jobBusy || busy || webBusy) return;
    if (cooling() && ['start', 'resume', 'defer'].includes(name)) return;
    if (workspaceBlocked() && ['new', 'select'].includes(name)) return;
    if (timer !== null) { window.clearTimeout(timer); timer = null; }
    jobBusy = true;
    ++statusSequence; // A pre-action status reply cannot overwrite this operation.
    const submitting = name === 'start' || name === 'resume';
    const switching = name === 'new' || name === 'select' || name === 'defer';
    let viaWeb = false;
    if (switching) audios.forEach(audio => audio.pause());
    if (submitting && support) {
      support.hidden = true;
      supportText.value = '';
      copyState.textContent = '';
    }
    controls();
    loadState.textContent = switching ? '正在打开分离记录，请稍候……' : name === 'resume' && latest && latest.recoveryKind === 'upload_processing' ? '正在检查原上传，不会重新上传；准备完成后继续分离……' : submitting ? '正在提交分离，请勿重复操作……' : '正在查询原任务……';
    try {
      const {response, result} = await request('/api/stems/' + name, {method: 'POST', headers: {
        'X-Fengling-Stem-Token': token, 'Content-Type': 'application/json'}, body: JSON.stringify(payload)});
      if (response.ok && result.ok && switching) { requestedSelection = null; resetView(true); }
      const reconciled = await load();
      if (!response.ok || !result.ok) {
        loadState.textContent = result.message || '本次操作未确认完成，请查询原任务，不要重新提交。';
        // 预检发现需要官网验证时还没提交、没扣积分；用户已勾选确认并点了开始，同一次点击直接转官网。
        viaWeb = name === 'start' && reconciled && payload.confirmed === true && verificationRoute();
        if (viaWeb) loadState.textContent = '';
      } else if (reconciled && latest && latest.busy) {
        if (submitting) markOwnSubmission();
        timer = window.setTimeout(observeLocal, 1000);
      } else if (reconciled) {
        if (submitting) markOwnSubmission();
        scheduleQuery();
      }
    } catch (_) {
      loadState.textContent = switching ? '暂未确认切换结果，请重新检测状态。原记录不会删除，不要重复点击制作下一首。' : name === 'refresh' ? '取回音轨所需时间较长，正在继续检测后台进度。不会重新分离，请保留窗口。' : '没有收到软件后台的完整回执。请点击“重新检测状态”；本次可能已提交，不能直接重新分离。';
      // A lost reply may have followed a successful charged request. Disable
      // submission until a successful read-only status response reconciles it.
      replyLost = true;
      latest = {...(latest || {trial: true}), canSubmit: false, canResume: false, canRefresh: false, canPause: false, canNew: false, canDefer: false};
      // Fetch timeout does not cancel the server's decode/download work. Only
      // observe status here; never retry the paid start action automatically.
      if (name === 'refresh') timer = window.setTimeout(observeLocal, 3000);
    } finally {
      jobBusy = false;
      controls();
    }
    if (viaWeb) await startWebHandoff(true);
  }
  if (newButton) newButton.addEventListener('click', () => {
    if (newButton.disabled) return;
    if (latest && latest.canDefer && !latest.canNew) {
      action('defer', {confirmed: true}); // After cooldown only; keep the old journal.
    } else action('new');
  });
  if (history) history.addEventListener('change', () => {
    if (!history.disabled && history.value && history.value !== (latest && latest.currentTaskId)) action('select', {taskId: history.value});
  });
  if (form) {
    consent.addEventListener('change', controls);
    function submitSong() {
      if (startButton.disabled) return;
      if (!latest.canResume && !songInput.value.trim()) {
        loadState.textContent = '请先粘贴 Suno 已生成歌曲的链接。'; return;
      }
      if (!consent.checked) {
        loadState.textContent = '请先勾选确认，再开始分轨。'; return;
      }
      requestedSelection = null; // 音轨在完成后选择；提交前不再预选。
      if (!latest.canResume && verificationRoute()) { loadState.textContent = ''; return startWebHandoff(true); }
      if (latest.canResume) return action('resume', {confirmed: consent.checked});
      else if (songInput.value.trim()) return action('start', {url: songInput.value.trim(), confirmed: consent.checked, mode: mode ? mode.value : 'lead_vocal'});
      else loadState.textContent = '请先粘贴 Suno 已生成歌曲的链接。';
    }
    form.addEventListener('submit', event => { event.preventDefault(); submitSong(); });
    songInput.addEventListener('input', () => { closeConfirmation(); controls(); });
    const refreshStatus = async () => {
      if (jobBusy || webBusy) return;
      if (timer !== null) { window.clearTimeout(timer); timer = null; }
      jobBusy = true;
      controls();
      const reconciled = await load();
      jobBusy = false;
      controls();
      reconcileWebHandoff();
      if (reconciled && latest.canRefresh) await action('refresh');
      else if (reconciled && latest.busy) timer = window.setTimeout(observeLocal, 3000);
      else if (reconciled) scheduleQuery();
    };
    refreshButton.addEventListener('click', refreshStatus);
    if (taskRefresh) taskRefresh.addEventListener('click', refreshStatus);
    pauseButton.addEventListener('click', () => action('pause'));
    window.addEventListener('beforeunload', () => {
      stopExportSettlement();
      if (timer !== null) window.clearTimeout(timer);
      if (exportTimer !== null) window.clearTimeout(exportTimer);
      if (webTimer !== null) window.clearTimeout(webTimer);
      if (cooldownTimer !== null) window.clearTimeout(cooldownTimer);
    });
  }
  async function observeLocal() {
    timer = null;
    if (jobBusy || webBusy || busy) {
      timer = window.setTimeout(observeLocal, 3000); return;
    }
    const ok = await load();
    if (!latest || !ok && latest.state === 'status_unavailable') return;
    if (latest.busy) timer = window.setTimeout(observeLocal, 3000);
    else scheduleQuery();
  }
  const route = path => '/api/stems/' + path + '?token=' + encodeURIComponent(token);
  function selectFormat() {
    links.forEach(link => {
      if (link.dataset.stemDownload.startsWith('selection:')) {
        link.href = route('download/selection-' + format.value) + '&tracks=' + encodeURIComponent(link.dataset.stemDownload.slice(10));
      } else link.href = route('download/' + link.dataset.stemDownload + '-' + format.value);
    });
  }
  format.addEventListener('change', selectFormat);
  function bindAudio(audio) {
    audio.addEventListener('play', () => audios.forEach(other => { if (audio !== other) other.pause(); }));
    audio.addEventListener('error', () => { saveState.textContent = '试听未能加载。请刷新此页；如果仍失败，请保留本地结果，不要重复提交分离。'; });
  }
  audios.forEach(bindAudio);
  function saveControls(value) {
    if (value) ++statusSequence;
    busy = value;
    format.disabled = value;
    links.forEach(item => value ? item.setAttribute('aria-disabled', 'true') : item.removeAttribute('aria-disabled'));
    checks.forEach(check => { check.disabled = value; });
    [pairRemove, pairExtract].forEach(check => { if (check) check.disabled = value; });
    if (selectAll) selectAll.disabled = value;
    if (!value && audioLoaded) {
      if (latest && latest.mode === 'auto_split') updateSelection();
      else updatePairSelection();
    }
    controls();
  }
  function exportUncertain() {
    saveState.textContent = '文件准备进度暂时无法确认，后台可能仍在转换或打包。请点击“重新检测文件准备进度”，不要重复下载；已有音轨会保留。';
    if (exportCheck) { exportCheck.hidden = false; exportCheck.disabled = false; }
  }
  function finishExport() {
    if (exportTimer !== null) { window.clearTimeout(exportTimer); exportTimer = null; }
    exportId = null;
    saveControls(false);
    // A status read during export may have disabled canNew/canSelect. Read
    // their authoritative values back when the activity has ended.
    settleExport();
  }
  function handleExportReadError(result) {
    if (['ACCOUNT_CHANGED', 'EXPORT_NOT_FOUND', 'LOGIN_REQUIRED', 'NOT_READY'].includes(result.errorCode)) {
      if (exportCheck) exportCheck.hidden = true;
      saveState.textContent = result.message || '账号或任务已变化，请查看当前任务后再下载。原分轨记录保留。';
      finishExport();
    } else exportUncertain();
  }
  function handleExport(result, responseOK = true) {
    if (exportCheck) exportCheck.hidden = true;
    const status = result.export;
    if (!responseOK || !result.ok) {
      saveState.textContent = result.message || '文件准备失败，请检查磁盘空间后重试。已分离的音轨会保留。';
      finishExport(); return;
    }
    if (!status) {
      saveState.textContent = '后台没有正在准备的下载文件，可以重新点击下载。不会重新提交分离。';
      finishExport(); return;
    }
    if (typeof status.id === 'string' && /^[a-zA-Z0-9_-]{1,96}$/.test(status.id)) exportId = status.id;
    if (status.state === 'preparing') {
      saveState.textContent = status.message || '正在准备下载文件：转换或打包中，请稍候，不要重复点击。';
      exportTimer = window.setTimeout(checkExport, 1000);
    } else if (status.state === 'ready' && typeof status.key === 'string' && /^[a-z0-9-]{1,100}$/.test(status.key)) {
      const download = document.createElement('a');
      download.href = route('download/' + status.key); download.download = ''; download.hidden = true;
      document.body.appendChild(download); download.click(); download.remove();
      saveState.textContent = '文件已准备好，已发起下载。请在浏览器下载列表确认是否完成；保存位置以浏览器设置为准。';
      finishExport();
    } else if (status.state === 'expired') {
      saveState.textContent = status.message || '下载准备已过期，请重新点击下载以重新打包；不会重新分离。';
      finishExport();
    } else if (status.state === 'failed') {
      saveState.textContent = status.message || '文件转换或打包失败，请检查磁盘空间后重试。已分离的音轨会保留。';
      finishExport();
    } else exportUncertain();
  }
  async function checkExport() {
    if (exportQueryBusy || jobBusy || webBusy) return;
    if (exportTimer !== null) { window.clearTimeout(exportTimer); exportTimer = null; }
    exportQueryBusy = true;
    saveControls(true);
    if (exportCheck) exportCheck.disabled = true;
    try {
      const suffix = exportId ? '?id=' + encodeURIComponent(exportId) : '';
      const {response, result} = await request('/api/stems/export/status' + suffix, {headers: {'X-Fengling-Stem-Token': token}, cache: 'no-store'}, 8000);
      if (!response.ok || !result.ok) handleExportReadError(result);
      else handleExport(result, true);
    } catch (_) { exportUncertain(); }
    finally { exportQueryBusy = false; if (exportCheck) exportCheck.disabled = false; }
  }
  async function restoreExport() {
    saveControls(true);
    try {
      const {response, result} = await request('/api/stems/export/status', {headers: {'X-Fengling-Stem-Token': token}, cache: 'no-store'}, 8000);
      if (!response.ok || !result.ok) { handleExportReadError(result); return; }
      if (!result.export) { saveControls(false); return; }
      // Refreshing a page must not silently download an already completed
      // export a second time. Let the user resume it explicitly.
      if (result.export.state === 'ready') {
        exportId = result.export.id;
        saveState.textContent = '上次准备的文件已就绪。点击“重新检测文件准备进度”可继续下载，不会重新分离。';
        if (exportCheck) exportCheck.hidden = false;
        saveControls(false);
      } else handleExport(result, true);
    } catch (_) { exportUncertain(); }
  }
  if (exportCheck) exportCheck.addEventListener('click', checkExport);
  async function prepareExport(kind, selectedFormat) {
    exportId = null;
    saveState.textContent = '正在准备下载文件；WAV 会转换，多个音轨会打包，请勿重复点击……';
    try {
      const {response, result} = await request('/api/stems/export', {method: 'POST', headers: {
        'X-Fengling-Stem-Token': token, 'Content-Type': 'application/json'}, body: JSON.stringify({kind, format: selectedFormat})});
      handleExport(result, response.ok);
    } catch (_) {
      // A lost POST reply is reconciled by reading the active export, never
      // by repeating the preparation request.
      exportUncertain();
      await checkExport();
    }
  }
  function bindLink(link) { link.addEventListener('click', async event => {
    event.preventDefault();
    if (link.dataset.stemDownload === 'selection:') { event.preventDefault(); saveState.textContent = '请先勾选至少一条音轨。'; return; }
    if (busy || jobBusy || webBusy || (latest && (latest.busy || latest.exportBusy))) return;
    saveControls(true);
    stopExportSettlement();
    const bridge = window.pywebview && window.pywebview.api;
    if (!bridge || !bridge.save_stem_result) {
      await prepareExport(link.dataset.stemDownload, format.value);
      return;
    }
    saveState.textContent = '请选择保存文件夹；随后会准备、转换或打包并校验文件，请勿重复点击……';
    try {
      const result = await bridge.save_stem_result(link.dataset.stemDownload, format.value);
      saveState.textContent = result.message || (result.ok ? '保存已完成。' : '保存未确认完成，请检查目标文件夹。已分离的音轨会保留。');
    } catch (_) {
      saveState.textContent = '保存未确认完成，请检查目标文件夹后再试。原始结果不会删除，也不会再次扣积分。';
    } finally {
      saveControls(false);
      settleExport();
    }
  }); }
  links.forEach(bindLink);
  function updatePairSelection() {
    const link = document.getElementById('stemDownloadMain');
    if (!link || !pairRemove || !pairExtract) return;
    const selected = [pairRemove.checked ? 'remove' : '', pairExtract.checked ? 'extract' : ''].filter(Boolean);
    requestedSelection = {taskId: viewTaskId, mode: 'lead_vocal', labels: new Set(selected)};
    link.dataset.stemDownload = selected.length === 2 ? 'pair' : selected[0] || 'selection:';
    link.textContent = selected.length === 2 ? '下载所选 2 条（ZIP）' : selected.length ? '下载「' + (selected[0] === 'remove' ? '伴奏' : '人声') + '」' : '请勾选要下载的音轨';
    if (!selected.length || busy) link.setAttribute('aria-disabled', 'true');
    else link.removeAttribute('aria-disabled');
    selectFormat();
  }
  [pairRemove, pairExtract].forEach(check => {
    if (check) check.addEventListener('change', () => { if (!busy && !jobBusy) updatePairSelection(); });
  });
  function updateSelection() {
    const chosen = checks.filter(check => check.checked);
    // 序号按后端返回的音轨顺序计（checks 按原顺序收集），与界面上卡片放在哪一栏无关。
    const selected = checks.flatMap((check, index) => check.checked ? [index] : []);
    requestedSelection = {taskId: viewTaskId, mode: 'auto_split', labels: new Set(chosen.map(check => check.dataset.stemLabel))};
    const link = document.getElementById('stemDownloadSelection');
    // 只选一条时直接下载这一条，不再包一层 ZIP。
    link.dataset.stemDownload = chosen.length === 1 ? chosen[0].dataset.stemKey : 'selection:' + selected.join(',');
    link.textContent = chosen.length === 1 ? '下载「' + chosen[0].dataset.stemLabel + '」'
      : chosen.length ? '下载所选 ' + chosen.length + ' 条（ZIP）' : '请勾选要下载的音轨';
    if (!chosen.length || busy) link.setAttribute('aria-disabled', 'true');
    else link.removeAttribute('aria-disabled');
    if (selectAll) selectAll.textContent = checks.length && checks.every(check => check.checked) ? '取消全选' : '全选';
    selectFormat();
  }
  const selectAll = document.getElementById('stemSelectAll');
  if (selectAll) selectAll.addEventListener('click', () => {
    if (busy) return;
    const value = !checks.every(check => check.checked);
    checks.forEach(check => { check.checked = value; });
    updateSelection();
  });
  // 结果区默认只勾最常用的两条并排在最前；其余音轨默认展开列在下面（可收起），12 条一眼都能看到。
  const PRIMARY_TRACKS = ['伴奏', '主唱'];
  function renderMulti(tracks) {
    multiTracks.replaceChildren(); checks = []; links = []; audios = [];
    if (moreTrackList) moreTrackList.replaceChildren();
    let extra = 0;
    const extraNames = [];
    const primaryCards = [];
    tracks.forEach(track => {
      const card = document.createElement('article'); card.className = 'stem-track';
      const label = document.createElement('label'); label.className = 'stem-track-select';
      const check = document.createElement('input'); check.type = 'checkbox';
      check.dataset.stemLabel = track.label; check.dataset.stemKey = track.key;
      const primary = PRIMARY_TRACKS.includes(track.label);
      check.checked = requestedSelection && requestedSelection.mode === 'auto_split' ? requestedSelection.labels.has(track.label) : primary && !track.silent;
      check.addEventListener('change', updateSelection); checks.push(check);
      const title = document.createElement('h3'); title.textContent = track.label;
      label.append(check, title);
      const note = document.createElement('p'); note.textContent = track.description || (track.silent ? '低音量 / 可能静音' : ''); note.hidden = !note.textContent;
      const duration = document.createElement('div'); duration.className = 'stem-duration';
      const audio = document.createElement('audio'); audio.controls = true; audio.preload = track.derived ? 'none' : 'metadata'; audio.src = route('audio/' + track.key + '-mp3');
      audio.setAttribute('aria-label', '试听' + track.label); audios.push(audio); bindAudio(audio);
      card.append(label, note, duration, audio);
      if (primary || !moreTrackList) primaryCards.push([PRIMARY_TRACKS.indexOf(track.label), card]);
      else { moreTrackList.append(card); extra += 1; extraNames.push(track.label); }
    });
    // 只改卡片摆放顺序；checks 仍按后端返回顺序收集，下载序号不受影响。
    primaryCards.sort((a, b) => (a[0] < 0 ? 99 : a[0]) - (b[0] < 0 ? 99 : b[0])).forEach(([, card]) => multiTracks.append(card));
    if (moreTracks) {
      moreTracks.hidden = !extra;
      if (moreTracksSummary) moreTracksSummary.textContent = '其余 ' + extra + ' 条：' + extraNames.slice(0, 4).join('、') + (extra > 4 ? ' 等' : '');
      moreTracks.open = true; // 每条任务首次显示结果时都展开；用户收起后，同一条任务不会被重新打开
    }
    const all = document.getElementById('stemDownloadAll'); all.dataset.stemDownload = 'all';
    const selected = document.getElementById('stemDownloadSelection');
    [all, selected].forEach(link => { links.push(link); if (!link.dataset.bound) { bindLink(link); link.dataset.bound = 'yes'; } });
    updateSelection();
  }
  async function refreshPanel() {
    // Login may finish while this initially hidden panel still shows its first
    // unauthenticated response. Re-entering only reads local status: never
    // query/submit a remote separation or interrupt an active task/export.
    if (panelRefreshPending || jobBusy || busy || webBusy || (latest && latest.busy)) return;
    panelRefreshPending = true;
    try {
      const reconciled = await load();
      // If this read superseded startup, preserve observation of an already
      // running local worker. Do not initiate a pending cloud task here.
      if (reconciled && latest && latest.busy && timer === null) timer = window.setTimeout(observeLocal, 3000);
    }
    finally { panelRefreshPending = false; }
  }
  // Leaving this module stops audio; entering reconciles a completed login.
  document.querySelectorAll('.tab-btn').forEach(button => button.addEventListener('click', () => {
    if (button.dataset.tab !== 'tabStems') audios.forEach(audio => audio.pause());
    else {
      if (stemTab && stemTab.dataset && stemTab.dataset.stemState === 'done') delete stemTab.dataset.stemState;
      refreshPanel();
    }
  }));
  async function load() {
    const sequence = ++statusSequence;
    try {
      const {response, result} = await request('/api/stems/status', {headers: {'X-Fengling-Stem-Token': token}, cache: 'no-store'}, 8000);
      if (sequence !== statusSequence) return false;
      if (!response.ok || !result.ok) throw new Error('unavailable');
      const nextTaskId = result.currentTaskId || null;
      const taskChanged = latest !== null && viewTaskId !== nextTaskId;
      const becameReady = result.webHandoffWindows && result.state === 'ready' && latest?.state !== 'ready';
      if (result.webHandoffWindows && result.webHandoffPending
          && handoffPhase(result) === 'verification_required' && handoffPhase(latest) !== 'verification_required') {
        webMessage = '';
      }
      if (taskChanged || ['login_required', 'account_required', 'unavailable'].includes(result.state)
        || result.webHandoffEnabled !== true || result.state === 'ready') clearWebHandoff();
      if (webUncertain || (result.webHandoffPending && handoffNeedsAttention(handoffPhase(result))
        && handoffPhase(latest) !== handoffPhase(result))) webMessage = '';
      webUncertain = false;
      // Keep choices through a transient read failure, but never apply another
      // song's selection after a switch (including a lost switch response).
      if (requestedSelection && requestedSelection.taskId !== nextTaskId) requestedSelection = null;
      if (viewTaskId !== null && viewTaskId !== nextTaskId) resetView(true);
      viewTaskId = nextTaskId;
      if (reviewKey(latest) !== reviewKey(result) || ['login_required', 'account_required', 'unavailable'].includes(result.state)) closeConfirmation();
      latest = result;
      watchCompletion(result, taskChanged);
      replyLost = false;
      cooldownReadAt = Date.now();
      startCooldownClock();
      if (support) {
        supportText.value = typeof result.supportText === 'string' ? result.supportText : '';
        support.hidden = !supportText.value;
        copyState.textContent = '';
      }
      renderHistory(result);
      controls();
      loadState.textContent = result.message;
      reconcileWebHandoff();
      if (result.canDefer) { const more = document.getElementById('stemMore'); if (more) more.open = true; }
      if (result.state !== 'ready') {
        document.getElementById('stemResults').hidden = true;
        audios.forEach(audio => audio.pause());
        audioLoaded = false;
        return true;
      }
      if (taskChanged) saveState.textContent = '已切换到这条分离记录，可试听和下载；不会重新分离。';
      else if (becameReady && !busy && !exportId) saveState.textContent = '';
      const multi = result.mode === 'auto_split' && Array.isArray(result.tracks);
      if (multiTracks) {
        multiTracks.hidden = !multi;
        document.getElementById('stemPairTracks').hidden = multi;
        document.getElementById('stemPairActions').hidden = multi;
        document.getElementById('stemMultiActions').hidden = !multi;
        if (moreTracks && !multi) moreTracks.hidden = true;
      }
      if (!audioLoaded) {
        if (multi && multiTracks) renderMulti(result.tracks);
        else {
          links = pairLinks.slice(); audios = pairAudios.slice();
          if (pairRemove && pairExtract) {
            pairRemove.checked = !requestedSelection || requestedSelection.mode !== 'lead_vocal' || requestedSelection.labels.has('remove');
            pairExtract.checked = !requestedSelection || requestedSelection.mode !== 'lead_vocal' || requestedSelection.labels.has('extract');
            updatePairSelection();
          }
          document.getElementById('stemRemoveAudio').src = route('audio/remove-mp3');
          document.getElementById('stemExtractAudio').src = route('audio/extract-mp3');
        }
        audioLoaded = true;
      }
      const seconds = Math.floor(result.duration);
      panel.querySelectorAll('.stem-duration').forEach(node => { node.textContent = Math.floor(seconds / 60) + ':' + String(seconds % 60).padStart(2, '0'); });
      selectFormat();
      document.getElementById('stemResults').hidden = false;
      return true;
    } catch (_) {
      if (sequence !== statusSequence) return false;
      closeConfirmation();
      clearWebHandoff();
      latest = {...(latest || {trial: true}), state: 'status_unavailable', canSubmit: false, canResume: false, canRefresh: false, canPause: false, canNew: false, canDefer: false};
      document.getElementById('stemResults').hidden = true;
      audios.forEach(audio => audio.pause());
      audioLoaded = false;
      controls();
      loadState.textContent = '暂时无法读取软件后台状态，请点击“重新检测状态”。检测不会重新提交分离或消耗积分。';
      return false;
    }
  }
  load().then(async ok => {
    if (ok && latest && latest.busy) timer = window.setTimeout(observeLocal, 3000);
    else if (ok && latest && latest.autoQuery) scheduleQuery();
    if (ok && latest && latest.state === 'ready') await restoreExport();
  });
})();
