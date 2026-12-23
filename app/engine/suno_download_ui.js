'use strict';

// Independent controls and requests: never alter upload/login/cooldown state.
(() => {
  const get = id => document.getElementById(id);
  const tokenMeta = document.querySelector('meta[name="fengling-download-token"]');
  const token = tokenMeta.content;
  // 链接输入框数量改由 HTML 决定（发现到第一个缺口为止），不再跟着批量上限算：
  // 上限一旦调大，原写法会 getElementById 拿到一串 null，让粘贴与提交静默报错。
  const inputs = [];
  for (let slot = 0; slot < 64; slot += 1) {
    const field = get('sunoDownloadUrl' + (slot ? slot + 1 : ''));
    if (!field) break;
    inputs.push(field);
  }
  // 批量上限由服务端注入（与 suno_download_jobs.MAX_BATCH_SIZE 同一个值），
  // 前端不再写死 10。刻意挂在下载令牌这同一个 meta 的 data 属性上、不新增
  // querySelector：既有页面夹具只接受 'meta[name="fengling-download-token"]'
  // 这一个选择器，多一次调用会打红整组下载/歌库 UI 测试。
  // 裸夹具页面拿不到该属性时回落到实际输入框数量，仍然不出现写死的数字。
  const injectedMaxBatch = Number(tokenMeta.getAttribute && tokenMeta.getAttribute('data-max-batch'));
  const maxBatch = Number.isInteger(injectedMaxBatch) && injectedMaxBatch > 0 ? injectedMaxBatch : inputs.length;
  const rows = new Map();
  let state = {status: 'idle', running: false};
  let pending = false, generation = 0, timer = null, disconnected = false, unloaded = false;
  let actionError = '';
  let polling = false, refreshAgain = false;
  const requests = new Set();
  const libraryPanel = get('sunoLibrarySongs');
  let library = {viewId: '', songs: [], loading: false, hasMore: false};
  const libraryRows = new Map(), librarySelected = new Set();
  let libraryHelpId = 0;
  let libraryPending = false, libraryEpoch = 0, libraryError = '';
  let deletingSong = '';
  // Queues belong to this window only. A reload never resumes remote writes.
  let libraryBatch = null, libraryBatchMessage = '';
  let uncertainRequest = null;
  try {
    const saved = JSON.parse(window.sessionStorage?.getItem('fengling-download-request') || 'null');
    if (saved && /^[a-f0-9]{32}$/.test(saved.id) && ['start', 'retry-failed'].includes(saved.path)) {
      uncertainRequest = saved; disconnected = true;
    }
  } catch (_) {}
  function rememberRequest(value) {
    uncertainRequest = value;
    try {
      if (value) window.sessionStorage?.setItem('fengling-download-request', JSON.stringify(value));
      else window.sessionStorage?.removeItem('fengling-download-request');
    } catch (_) {}
  }

  const jobs = () => Array.isArray(state.jobs) ? state.jobs : [];
  const active = job => !!job.running || job.status === 'queued' || job.status === 'running';
  const counts = () => {
    const items = jobs();
    if (!items.length) return {total: state.jobId ? 1 : 0, succeeded: +(state.status === 'succeeded'),
      failed: +(state.status === 'failed'), cancelled: +(state.status === 'cancelled'), running: +!!state.running};
    return {total: items.length, succeeded: items.filter(job => job.status === 'succeeded').length,
      failed: items.filter(job => job.status === 'failed').length,
      cancelled: items.filter(job => job.status === 'cancelled').length, running: items.filter(active).length};
  };
  const busy = () => !!state.operationPending || !!state.running || jobs().some(active);
  const hasSupport = () => !!state.supportId || jobs().some(job => !!job.supportId);
  const operationFailed = () => !!state.failedBeforeStart && !!state.supportId;
  const batchBusy = () => !!libraryBatch;
  const selectedSongs = () => library.songs.filter(song => song.selectable && librarySelected.has(song.id));
  const visibleSelectableSongs = () => {
    const search = get('sunoLibrarySearch')?.value.trim().toLocaleLowerCase() || '';
    return library.songs.filter(song => song.selectable && (!search || (song.title || '').toLocaleLowerCase().includes(search)));
  };
  function batchSummary(batch, detail = '') {
    const verb = batch.kind === 'delete' ? '已确认移入回收站' : '已保存';
    const live = batch.kind === 'download' && batch.current.length && ownDownloadState(batch) &&
      counts().total === batch.current.length ? counts().succeeded : 0;
    return '共 ' + batch.total + ' 首 · ' + verb + ' ' + (batch.succeeded + live) + ' 首' +
      (batch.failed ? ' · 未完成 ' + batch.failed + ' 首' : '') +
      (batch.unconfirmed ? ' · 结果待核对 ' + batch.unconfirmed + ' 首' : '') +
      ' · 未处理 ' + (batch.total - batch.cursor) + ' 首。' + detail;
  }
  function updateBatchMessage(batch, detail) {
    libraryBatchMessage = batchSummary(batch, detail);
    const node = get('sunoLibraryBatchStatus');
    if (node) { node.textContent = libraryBatchMessage; node.classList.toggle('hidden', false); }
  }
  function stopQueuedWork(reason) {
    if (!libraryBatch) return;
    libraryBatch.stopRequested = true;
    libraryBatch.stopReason = reason;
    if (libraryBatch.wake) { const wake = libraryBatch.wake; libraryBatch.wake = null; wake(); }
  }
  function finishBatch(batch, detail) {
    if (libraryBatch !== batch) return;
    updateBatchMessage(batch, detail);
    libraryBatch = null;
    if (!unloaded) { controls(); refreshSoon(); }
  }
  function error(message) {
    get('sunoDownloadError').textContent = message || '';
    get('sunoDownloadError').classList.toggle('hidden', !message);
  }
  function controls() {
    const locked = pending || busy() || disconnected || !!deletingSong || !!library.deleting || batchBusy();
    get('sunoDownloadStart').disabled = locked || !!state.directoryError;
    inputs.forEach(input => { input.disabled = locked; });
    get('sunoDownloadFormat').disabled = locked;
    get('sunoDownloadCancel').disabled = pending || disconnected || !!state.operationPending || !busy() ||
      (jobs().length ? !jobs().some(job => active(job) && job.phase !== 'cancelling') : state.phase === 'cancelling');
    get('sunoDownloadRetryFailed').disabled = locked || !!state.directoryError || !counts().failed || Number(state.retryCooldownSeconds) > 0;
    get('sunoDownloadChooseFolder').disabled = locked || !window.pywebview?.api?.choose_download_folder;
    get('sunoDownloadOpenFolder').disabled = pending || disconnected ||
      (!counts().succeeded && (busy() || !state.outputDirectory || !!state.directoryError));
    get('sunoDownloadCopySupport').disabled = pending || disconnected || !hasSupport();
    for (const {job, cancel, support} of rows.values()) {
      cancel.disabled = pending || disconnected || !active(job) || job.phase === 'cancelling';
      support.disabled = pending || disconnected || !job.supportId;
    }
    libraryControls();
  }
  function libraryControls() {
    if (!libraryPanel) return;
    const deleting = !!deletingSong || !!library.deleting;
    const locked = pending || busy() || disconnected || libraryPending || library.loading || deleting || batchBusy();
    const lockReason = disconnected ? '正在重新连接下载后台，请稍候。' :
      pending || busy() ? '当前下载正在处理，请完成或取消后再下载。' :
      libraryPending || library.loading ? '正在同步歌曲，请稍候。' : batchBusy() ? '批量任务处理中；可先停止后续任务。' : '';
    get('sunoLibrarySync').disabled = libraryPending || library.loading || deleting || batchBusy() || Number(library.cooldownSeconds) > 0;
    get('sunoLibraryMore').disabled = libraryPending || library.loading || deleting || batchBusy() || !library.hasMore || Number(library.cooldownSeconds) > 0;
    get('sunoLibraryCancel').disabled = !libraryPending && !library.loading;
    get('sunoLibraryDownload').disabled = locked || !librarySelected.size || !!state.directoryError;
    const visible = visibleSelectableSongs();
    const visibleSelected = visible.filter(song => librarySelected.has(song.id)).length;
    const hiddenSelected = librarySelected.size - visibleSelected;
    get('sunoLibrarySelection').textContent = '已选 ' + librarySelected.size + ' 首' +
      (hiddenSelected ? '（其中 ' + hiddenSelected + ' 首被当前筛选隐藏）' : '');
    for (const [id, disabled] of [
      ['sunoLibrarySelectAll', locked || !visible.length || visibleSelected === visible.length],
      ['sunoLibrarySelectNone', locked || !librarySelected.size],
      ['sunoLibraryInvertSelection', locked || !visible.length],
      ['sunoLibraryDeleteSelected', locked || !librarySelected.size || Number(library.cooldownSeconds) > 0],
    ]) { const button = get(id); if (button) button.disabled = disabled; }
    const stop = get('sunoLibraryBatchStop');
    if (stop) {
      stop.classList.toggle('hidden', !libraryBatch);
      stop.disabled = !libraryBatch || libraryBatch.stopRequested;
      stop.textContent = libraryBatch?.stopRequested ? '正在停止…' :
        libraryBatch?.kind === 'download' ? '停止批量下载' : '停止后续删除';
    }
    const status = get('sunoLibraryBatchStatus');
    if (status) { status.textContent = libraryBatchMessage; status.classList.toggle('hidden', !libraryBatchMessage); }
    for (const [id, row] of libraryRows) {
      const unavailable = row.song.selectable ? '' : '歌曲尚未完成，暂不能下载。';
      row.checkbox.disabled = locked || !row.song.selectable;
      row.checkbox.checked = librarySelected.has(id);
      row.checkbox.title = lockReason || unavailable || '选择这首歌';
      row.download.disabled = locked || !row.song.selectable || !!state.directoryError;
      row.download.title = lockReason || unavailable || (state.directoryError ? '请先选择可用的保存文件夹。' : '下载已有音频，不消耗 Suno 积分');
      row.download.textContent = row.song.selectable ? '下载' : '暂不可下载';
      row.remove.disabled = locked || Number(library.cooldownSeconds) > 0;
      row.remove.textContent = deletingSong === id ? '核对中…' : '删除';
      row.remove.title = '仅移入 Suno 回收站，不删除本地文件';
    }
  }
  function downloadLibrarySongs(songs) {
    if (pending || busy() || disconnected || libraryPending || library.loading || deletingSong || library.deleting || batchBusy() || state.directoryError || unloaded) return;
    const urls = songs.filter(song => song.selectable).map(song => song.songUrl);
    if (!library.viewId || !urls.length || urls.length > maxBatch) return;
    // Same endpoint and resolver as pasted links; no generation/credit API.
    act(() => request('start', {urls, format: get('sunoDownloadFormat').value, libraryViewId: library.viewId}));
  }
  function renderLibrary(next, filterOnly = false) {
    if (!libraryPanel || !next || !Array.isArray(next.songs)) return;
    if (next.instanceId && next.instanceId === library.instanceId && Number(next.revision) < Number(library.revision)) return;
    if (library.viewId !== next.viewId) {
      stopQueuedWork('歌曲列表或账号已变化，已停止后续任务；请核对当前任务结果后重新选择。');
      librarySelected.clear(); libraryEpoch += 1; libraryError = '';
    }
    library = next;
    const ids = new Set();
    const search = get('sunoLibrarySearch').value.trim().toLocaleLowerCase();
    let visible = 0;
    for (const song of next.songs) {
      if (!song || typeof song.id !== 'string' || typeof song.songUrl !== 'string') continue;
      ids.add(song.id);
      let row = libraryRows.get(song.id);
      if (!row) {
        const card = make('div', 'library-song', libraryPanel);
        const checkbox = make('input', 'library-song-check', card);
        checkbox.type = 'checkbox';
        const image = make('img', 'library-song-cover', card);
        image.alt = ''; image.loading = 'lazy'; image.referrerPolicy = 'no-referrer';
        const text = make('span', 'library-song-text', card);
        const title = make('span', 'library-song-title', text);
        const detail = make('span', 'library-song-detail', text);
        const date = make('span', 'library-song-date', detail);
        const songStatus = make('span', 'library-song-state', detail);
        const help = make('span', 'help-tip', detail);
        const helpButton = make('button', 'help-tip-trigger', help);
        helpButton.type = 'button'; helpButton.textContent = 'i';
        helpButton.setAttribute('aria-expanded', 'false');
        const helpContent = make('span', 'help-tip-content', help);
        const helpId = 'sunoLibrarySongHelp' + (++libraryHelpId);
        helpContent.id = helpId;
        helpContent.setAttribute('role', 'tooltip');
        helpButton.setAttribute('aria-controls', helpId);
        helpButton.setAttribute('aria-describedby', helpId);
        const download = make('button', 'library-song-download primary', card);
        download.type = 'button';
        const remove = make('button', 'library-song-delete red', card);
        remove.type = 'button';
        row = {card, checkbox, image, title, detail, date, songStatus, help,
          helpButton, helpContent, download, remove, song};
        libraryRows.set(song.id, row);
        download.addEventListener('click', () => {
          if (!download.disabled) downloadLibrarySongs([row.song]);
        });
        remove.addEventListener('click', () => { if (!remove.disabled) deleteLibrarySong(row.song); });
        const updateSelection = () => {
          if (checkbox.disabled) return;
          if (checkbox.checked) librarySelected.add(row.song.id);
          else librarySelected.delete(row.song.id);
          libraryControls();
        };
        card.addEventListener('click', event => {
          if (event.target === checkbox || event.target === download || event.target === remove ||
              event.target === help || event.target === helpButton || event.target === helpContent || checkbox.disabled) return;
          checkbox.checked = !checkbox.checked;
          updateSelection();
        });
        checkbox.addEventListener('change', updateSelection);
      }
      row.song = song;
      row.title.textContent = song.title || '未命名歌曲';
      row.checkbox.setAttribute('aria-label', '选择 ' + row.title.textContent);
      row.download.setAttribute('aria-label', '下载 ' + row.title.textContent);
      row.remove.setAttribute('aria-label', '删除 ' + row.title.textContent);
      // Suno's created_at describes song creation, not necessarily an upload.
      // Keep the row quiet without concealing incomplete/failed song states.
      const createdAt = typeof song.createdAt === 'string' ? song.createdAt.trim() : '';
      const day = createdAt.match(/^\d{4}-\d{2}-\d{2}(?=$|[ T])/);
      row.date.textContent = day ? '日期：' + day[0] : '';
      row.date.classList.toggle('hidden', !day);
      row.songStatus.textContent = song.selectable ? '' :
        (song.statusText && song.statusText !== '已完成' ? song.statusText : '暂不可下载');
      row.songStatus.classList.toggle('hidden', !!song.selectable);
      row.helpButton.setAttribute('aria-label', row.title.textContent + '的歌曲详情');
      row.helpContent.textContent = [
        day ? '日期来自 Suno 的歌曲创建记录，不一定是上传日期。' : '',
        song.durationText ? '时长：' + song.durationText + '。' : '',
        day && createdAt !== day[0] ? '创建时间：' + createdAt + '。' : '',
      ].filter(Boolean).join(' ');
      row.help.classList.toggle('hidden', !row.helpContent.textContent);
      // URLs are server-allowlisted; no returned text becomes HTML.
      if (row.imageUrl !== song.imageUrl) {
        if (song.imageUrl) row.image.src = song.imageUrl;
        else row.image.removeAttribute('src');
        row.imageUrl = song.imageUrl;
      }
      row.image.classList.toggle('hidden', !song.imageUrl);
      const hiddenBySearch = !!search && !(song.title || '').toLocaleLowerCase().includes(search);
      row.card.classList.toggle('hidden', hiddenBySearch);
      if (!hiddenBySearch) visible += 1;
      row.card.setAttribute('data-selectable', song.selectable ? 'true' : 'false');
      if (!song.selectable) librarySelected.delete(song.id);
    }
    for (const [id, row] of libraryRows) {
      if (!ids.has(id)) { row.card.remove(); libraryRows.delete(id); librarySelected.delete(id); }
    }
    // Filtering is local presentation only: do not replace synchronization,
    // deletion or error feedback with a misleading empty-library message.
    if (!filterOnly) {
      get('sunoLibraryStatus').textContent = libraryError || next.message || '点击同步，读取当前 Suno 账号的歌曲。';
      if (Number(next.cooldownSeconds) > 0) get('sunoLibraryStatus').textContent += ' 约 ' + Math.ceil(next.cooldownSeconds) + ' 秒后可重试。';
      if (next.limitReached) get('sunoLibraryStatus').textContent += ' 当前已显示最近 500 首；其他歌曲可粘贴链接下载。';
    }
    const notice = get('sunoLibraryFilterNotice');
    const summary = get('sunoLibraryFilterSummary');
    notice.classList.toggle('hidden', !search);
    let filterMessage = '';
    if (search) {
      const total = ids.size;
      if (!total) {
        filterMessage = '搜索筛选已开启，仅搜索已同步的歌曲。当前没有已同步列表，请先查看上方同步状态，或清除筛选。';
      } else if (!visible) {
        filterMessage = '没有匹配的歌曲。已同步 ' + total + ' 首，但全部被当前搜索条件隐藏；清除筛选即可显示，不需要重新同步。';
      } else {
        filterMessage = '搜索筛选已开启：已同步 ' + total + ' 首，当前显示 ' + visible + ' 首，另 ' + (total - visible) + ' 首被隐藏。';
      }
      if (total && next.hasMore) filterMessage += ' 搜索只覆盖已同步列表，可点击“加载更多歌曲”继续查找。';
    }
    // Keep live-region text stable during background polling.
    if (summary.textContent !== filterMessage) summary.textContent = filterMessage;
    libraryControls();
  }
  async function libraryRequest(action, payload) {
    const controller = new AbortController(); requests.add(controller);
    const timeout = setTimeout(() => controller.abort(), action === 'delete' ? 45000 : 30000);
    try {
      const response = await fetch('/api/download/library/' + action, {
        method: 'POST', cache: 'no-store', signal: controller.signal,
        headers: {'Content-Type': 'application/json', 'X-Fengling-Download-Token': token},
        body: JSON.stringify(payload),
      });
      const data = await response.json();
      if (!response.ok || data.ok === false) {
        const failure = new Error(data.message || '歌曲同步未完成，请稍后重试。');
        failure.errorCode = data.errorCode || '';
        throw failure;
      }
      return data;
    } finally { clearTimeout(timeout); requests.delete(controller); }
  }
  async function syncLibrary(more) {
    if (libraryPending || library.loading || deletingSong || library.deleting || batchBusy() || Number(library.cooldownSeconds) > 0 || unloaded) return;
    libraryPending = true; libraryError = ''; const epoch = libraryEpoch;
    get('sunoLibraryStatus').textContent = '正在同步 Suno 歌曲…'; libraryControls();
    try {
      const next = await libraryRequest('sync', {more, viewId: library.viewId || ''});
      if (!unloaded && epoch === libraryEpoch) renderLibrary(next);
      // Status polling may have observed a new view while this request was
      // in flight. Its newer account-scoped state must win over this reply.
    } catch (exc) {
      if (!unloaded && epoch === libraryEpoch) {
        libraryError = exc.name === 'AbortError' ? '暂未收到同步结果，正在核对状态；不需要反复点击。' :
          (exc.message || '歌曲同步未完成，请稍后重试。');
        get('sunoLibraryStatus').textContent = libraryError;
      }
    } finally { libraryPending = false; if (!unloaded) { libraryControls(); refreshSoon(); } }
  }
  async function deleteLibrarySong(song) {
    if (deletingSong || library.deleting || batchBusy() || pending || busy() || disconnected || libraryPending || library.loading || unloaded) return;
    const epoch = libraryEpoch, viewId = library.viewId;
    if (!window.confirm('将“' + song.title + '”移入 Suno 回收站？\n只影响当前 Suno 账号的在线歌曲，不删除已下载到电脑的文件。')) return;
    deletingSong = song.id; libraryError = ''; controls();
    get('sunoLibraryStatus').textContent = '正在删除并核对 Suno 结果，请稍候，不要重复点击。';
    try {
      const result = await libraryRequest('delete', {songId: song.id, viewId, confirmed: true});
      if (!unloaded && epoch === libraryEpoch) {
        if (result.library) renderLibrary(result.library);
        libraryError = result.message;
        get('sunoLibraryStatus').textContent = libraryError;
      }
    } catch (exc) {
      if (!unloaded && epoch === libraryEpoch) {
        libraryError = exc.name === 'AbortError' ? '删除结果暂未确认，请到 Suno 回收站核对。再次点击只核对原结果，不会自动重复删除。' : exc.message;
        get('sunoLibraryStatus').textContent = libraryError;
      }
    } finally { deletingSong = ''; if (!unloaded) { controls(); refreshSoon(); } }
  }
  function newLibraryBatch(kind, songs) {
    return {kind, songs: songs.map(song => ({...song})), total: songs.length, cursor: 0,
      succeeded: 0, failed: 0, unconfirmed: 0, viewId: library.viewId, epoch: libraryEpoch,
      format: get('sunoDownloadFormat').value, stopRequested: false, stopReason: '',
      current: [], batchId: '', jobId: '', wake: null};
  }
  function batchStillOwned(batch) {
    return libraryBatch === batch && !unloaded && batch.viewId === library.viewId && batch.epoch === libraryEpoch;
  }
  function ownDownloadState(batch) {
    return batch.batchId ? state.batchId === batch.batchId :
      !!batch.jobId && state.jobId === batch.jobId && !state.batchId;
  }
  function batchConfirmation(songs, action) {
    const visibleIds = new Set(visibleSelectableSongs().map(song => song.id));
    const hidden = songs.filter(song => !visibleIds.has(song.id)).length;
    const preview = songs.slice(0, 5).map(song => '• ' + (song.title || '未命名歌曲')).join('\n');
    return action + '已选的 ' + songs.length + ' 首歌曲？' +
      (hidden ? '\n注意：其中 ' + hidden + ' 首被当前搜索条件隐藏，也包含在本次操作内。' : '') +
      '\n' + preview + (songs.length > 5 ? '\n……另 ' + (songs.length - 5) + ' 首' : '');
  }
  async function cancelOwnedDownloads(batch) {
    if (!batchStillOwned(batch) || !ownDownloadState(batch) || disconnected || pending) return;
    // No unscoped cancel-all: another window may own a replacement batch.
    const ids = jobs().filter(job => active(job) && (!batch.cancelOnlyJobId || job.jobId === batch.cancelOnlyJobId))
      .map(job => job.jobId).filter(Boolean);
    if (!ids.length && !jobs().length && active(state) && state.jobId &&
        (!batch.cancelOnlyJobId || state.jobId === batch.cancelOnlyJobId)) ids.push(state.jobId);
    for (const jobId of ids) {
      if (!batchStillOwned(batch) || !ownDownloadState(batch) || disconnected) break;
      await act(() => request('cancel', {jobId}));
    }
  }
  async function downloadSelectedSongs() {
    if (get('sunoLibraryDownload').disabled || batchBusy() || unloaded) return;
    const songs = selectedSongs();
    if (!songs.length || !library.viewId) return;
    const visibleIds = new Set(visibleSelectableSongs().map(song => song.id));
    if ((songs.length > maxBatch || songs.some(song => !visibleIds.has(song.id))) &&
        !window.confirm(batchConfirmation(songs, '下载') + '\n每批最多 ' + maxBatch + ' 首，自动依次下载；下载已有音频不消耗 Suno 积分。')) return;
    const batch = newLibraryBatch('download', songs);
    libraryBatch = batch; controls();
    try {
      while (batch.cursor < batch.total && batchStillOwned(batch) && !batch.stopRequested) {
        if (pending || busy() || disconnected || uncertainRequest || state.directoryError || library.loading || library.deleting || Number(state.retryCooldownSeconds) > 0 || Number(library.cooldownSeconds) > 0) {
          batch.stopReason = '当前状态不适合继续下载，已停止后续批次；不会自动重试。'; break;
        }
        if (batch.cursor && !ownDownloadState(batch)) {
          batch.stopReason = '下载任务已被其他操作替换，已停止后续批次，不会取消其他任务。'; break;
        }
        batch.current = batch.songs.slice(batch.cursor, batch.cursor + maxBatch);
        batch.cursor += batch.current.length;
        batch.batchId = ''; batch.jobId = '';
        updateBatchMessage(batch, '正在提交第 ' + Math.ceil(batch.cursor / maxBatch) + ' 批，请勿重复点击。');
        pending = true; generation += 1; controls(); actionError = ''; error('');
        try {
          const result = await request('start', {urls: batch.current.map(song => song.songUrl),
            format: batch.format, libraryViewId: batch.viewId});
          if (unloaded) return;
          if (!batchStillOwned(batch)) {
            batch.unconfirmed += batch.current.length; batch.current = [];
            batch.stopReason = '账号或列表已变化，本批结果待核对；后续批次未提交。'; break;
          }
          batch.batchId = typeof result.batchId === 'string' ? result.batchId : '';
          batch.jobId = typeof result.jobId === 'string' ? result.jobId : '';
          render(result);
        } catch (exc) {
          if (unloaded) return;
          if (exc.uncertain) { disconnected = true; refreshAgain = true; batch.unconfirmed += batch.current.length; }
          else batch.failed += batch.current.length;
          if (exc.downloadState && batchStillOwned(batch)) render(exc.downloadState);
          batch.stopReason = exc.message || '本批下载未完成，请查看下载区；未自动重试。';
          actionError = batch.stopReason; error(actionError); batch.current = []; break;
        } finally { pending = false; if (!unloaded) { controls(); refreshSoon(); } }
        if (!batch.batchId && !batch.jobId) {
          batch.unconfirmed += batch.current.length; batch.current = [];
          batch.stopReason = '未取得可核对的任务编号，已停止后续批次，请查看下载区。'; break;
        }
        while (batchStillOwned(batch) && !batch.stopRequested && !disconnected && ownDownloadState(batch) && busy()) {
          updateBatchMessage(batch, '本批处理中 ' + batch.current.length + ' 首；完成后才会开始下一批。');
          await new Promise(resolve => { batch.wake = resolve; });
        }
        if (batch.stopRequested && ownDownloadState(batch)) await cancelOwnedDownloads(batch);
        if (!batchStillOwned(batch) || disconnected || !ownDownloadState(batch)) {
          batch.unconfirmed += batch.current.length; batch.current = [];
          batch.stopReason = batch.stopReason || '连接或任务归属已变化，请在下载区核对本批结果；后续批次未提交。'; break;
        }
        const count = counts();
        if (count.total !== batch.current.length) {
          batch.unconfirmed += batch.current.length;
          batch.stopReason = '本批回执数量不一致，已停止后续批次，请核对下载区结果。';
        } else {
          batch.succeeded += count.succeeded;
          batch.failed += count.failed + count.cancelled;
          batch.unconfirmed += Math.max(0, count.total - count.succeeded - count.failed - count.cancelled);
          if (count.succeeded !== count.total) batch.stopReason = batch.stopReason || '本批尚有未完成项目，已停止后续批次；不会自动重试。';
        }
        batch.current = [];
        if (batch.stopRequested || batch.failed || batch.unconfirmed) break;
        if (!batch.batchId && batch.cursor < batch.total) {
          batch.stopReason = '当前回执缺少批次编号，已停止自动续批；请核对本批结果。'; break;
        }
        // Yield to a fresh status read before replacing the completed batch.
        if (batch.cursor < batch.total) {
          await new Promise(resolve => { batch.wake = resolve; refreshSoon(); });
        }
      }
    } finally {
      finishBatch(batch, batch.stopReason || (batch.stopRequested ? '已停止后续任务，已保存文件保留。' : '批量下载完成，文件保存在所选保存文件夹。'));
    }
  }
  async function deleteSelectedSongs() {
    const button = get('sunoLibraryDeleteSelected');
    if (!button || button.disabled || batchBusy() || unloaded) return;
    const songs = selectedSongs();
    if (!songs.length || !library.viewId || !window.confirm(batchConfirmation(songs, '删除') +
        '\n仅移入当前 Suno 账号的回收站，不删除本地文件。逐首核对，遇到失败或限流即停止。')) return;
    const batch = newLibraryBatch('delete', songs);
    libraryBatch = batch; libraryError = ''; controls();
    try {
      for (const song of batch.songs) {
        if (!batchStillOwned(batch) || batch.stopRequested || disconnected || busy() || pending || library.loading || library.deleting || Number(library.cooldownSeconds) > 0) break;
        batch.cursor += 1; deletingSong = song.id;
        updateBatchMessage(batch, '正在核对第 ' + batch.cursor + ' 首，停止只影响尚未发出的删除。'); controls();
        try {
          const result = await libraryRequest('delete', {songId: song.id, viewId: batch.viewId, confirmed: true});
          if (!batchStillOwned(batch) || result.deletedId !== song.id) {
            batch.unconfirmed += 1;
            batch.stopReason = '当前删除结果或账号归属未确认，已停止后续删除，请到 Suno 回收站核对。'; break;
          }
          batch.succeeded += 1; librarySelected.delete(song.id);
          if (result.library) renderLibrary(result.library);
          if (result.message && result.message.includes('保护记录未能更新')) {
            batch.stopReason = result.message; break;
          }
        } catch (exc) {
          const definitelyRejected = ['SUNO_RATE_LIMITED', 'LOGIN_REQUIRED', 'SUNO_FORBIDDEN', 'LIBRARY_STALE', 'LIBRARY_BUSY',
            'DELETE_CONFIRMATION', 'DELETE_STORAGE', 'APP_CLOSING', 'INVALID_REQUEST'].includes(exc.errorCode);
          if (definitelyRejected) batch.failed += 1; else batch.unconfirmed += 1;
          batch.stopReason = (exc.name === 'AbortError' ? '删除结果暂未确认，请到 Suno 回收站核对。' : exc.message) + ' 已停止后续删除，不会自动重试。'; break;
        } finally { deletingSong = ''; if (!unloaded) controls(); }
        if (batch.cursor < batch.total && batchStillOwned(batch) && !batch.stopRequested) {
          updateBatchMessage(batch, '稍候继续下一首；可停止后续任务。');
          await new Promise(resolve => setTimeout(resolve, 1000));
        }
      }
    } finally {
      deletingSong = '';
      finishBatch(batch, batch.stopReason || (batch.stopRequested ? '已停止后续删除；已发出的这一首已核对。' :
        batch.cursor === batch.total ? '批量删除完成，本地文件保留。' : '当前状态发生变化，已停止后续删除，请先核对。'));
    }
  }
  function setProgress(progress, bar, rawValue, message) {
    const raw = Number(rawValue);
    const value = rawValue == null || !Number.isFinite(raw) ? null : Math.max(0, Math.min(100, raw));
    if (value == null) progress.removeAttribute('aria-valuenow');
    else progress.setAttribute('aria-valuenow', String(value));
    progress.setAttribute('aria-valuetext', message);
    bar.style.width = (value == null ? 0 : value) + '%';
  }
  function details(job) {
    const result = [];
    if (job.title) result.push(job.title);
    if (job.phase === 'downloading' && job.receivedBytes) {
      const mb = n => (n / 1024 / 1024).toFixed(1) + ' MB';
      result.push(mb(job.receivedBytes) + (job.totalBytes ? ' / ' + mb(job.totalBytes) : ' · 总大小未知'));
    }
    if (job.status === 'succeeded' && job.filename) result.push('已保存：' + job.filename);
    if (job.supportId) result.push('排障编号：' + job.supportId);
    return result.join(' · ');
  }
  function make(tag, className, parent) {
    const element = document.createElement(tag);
    element.className = className;
    if (parent) parent.appendChild(element);
    return element;
  }
  function renderJobs() {
    const present = new Set();
    jobs().forEach((job, index) => {
      const key = job.itemId || job.jobId;
      if (!key) return;
      present.add(key);
      let row = rows.get(key);
      if (!row) {
        const card = make('div', 'download-job', get('sunoDownloadJobs'));
        const head = make('div', 'download-job-head', card);
        const title = make('div', 'download-job-title', head);
        const actions = make('div', 'download-job-actions', head);
        const cancel = make('button', '', actions);
        cancel.type = 'button'; cancel.textContent = '取消这首';
        const support = make('button', '', actions);
        support.type = 'button'; support.textContent = '复制排障信息';
        const progress = make('div', 'progress', card);
        progress.setAttribute('role', 'progressbar');
        progress.setAttribute('aria-valuemin', '0'); progress.setAttribute('aria-valuemax', '100');
        const bar = make('div', 'bar', progress);
        const message = make('p', 'download-job-message', card);
        const detail = make('p', 'hint', card);
        row = {card, title, cancel, support, progress, bar, message, detail, job};
        rows.set(key, row);
        cancel.addEventListener('click', () => cancelJob(row.job));
        support.addEventListener('click', () => {
          if (row.job.supportId) act(() => copySupport(row.job.jobId, support));
        });
      }
      if (row.job.jobId !== job.jobId) row.support.textContent = '复制排障信息';
      row.job = job;
      row.card.setAttribute('data-state', job.status || 'idle');
      row.title.textContent = (index + 1) + '. ' + (job.title || '歌曲 ' + (index + 1));
      row.progress.setAttribute('aria-label', '第 ' + (index + 1) + ' 首下载进度');
      row.message.textContent = (job.message || '等待下载。') + (job.warningMessage ? ' ' + job.warningMessage : '');
      row.detail.textContent = details(job) || job.url || '';
      row.cancel.classList.toggle('hidden', !active(job));
      row.support.classList.toggle('hidden', !job.supportId);
      setProgress(row.progress, row.bar, job.progress, row.message.textContent);
    });
    for (const [key, row] of rows) {
      if (!present.has(key)) { row.card.remove(); rows.delete(key); }
    }
  }
  function render(next) {
    // Native/legacy responses may contain only one job or changed settings.
    // They must not erase the other rows of a current batch.
    if (jobs().length && !Array.isArray(next.jobs) && next.batchId === undefined) {
      next = {...state, ...(next.outputDirectory ? {outputDirectory: next.outputDirectory} : {})};
    }
    state = next;
    if (next.library) renderLibrary(next.library);
    const count = counts();
    let message = (next.message || '等待下载。') + (next.warningMessage ? ' ' + next.warningMessage : '');
    if (jobs().length) {
      const parts = ['已保存 ' + count.succeeded + ' / ' + count.total + ' 首'];
      if (count.running) parts.push('处理中 ' + count.running + ' 首');
      if (count.failed) parts.push('失败 ' + count.failed + ' 首');
      if (count.cancelled) parts.push('已取消 ' + count.cancelled + ' 首');
      message = parts.join(' · ');
      if (!busy()) message += count.succeeded ? '。成功的文件已保留。' : '。本批次未保存歌曲，请查看下方每首的结果。';
      if (next.rateLimited || Number(next.retryCooldownSeconds) > 0) {
        message += ' 请求过于频繁，已暂停相关重试。' + (Number(next.retryCooldownSeconds) > 0 ?
          '本机保护等待约 ' + Math.ceil(next.retryCooldownSeconds) + ' 秒后可再试；' : '') + 'Suno 届时仍可能限制，请勿反复点击。';
      }
    }
    if (next.recoveryNotice) message += ' ' + next.recoveryNotice;
    setProgress(get('sunoDownloadProgress'), get('sunoDownloadBar'), next.progress, message);
    get('sunoDownloadStatus').textContent = message;
    const batchDetail = '每首的结果分别列在下方；失败或取消不会删除已经保存的歌曲。';
    get('sunoDownloadDetail').textContent = operationFailed() ?
      '本次操作未开始：' + (next.message || '请查看错误提示。') + ' · 排障编号：' + next.supportId +
        (jobs().length ? '。下方仍为上一批的结果，成功文件不会丢失。' : '') :
      (jobs().length ? batchDetail : details(next));
    get('sunoDownloadCopySupport').textContent = operationFailed() ? '复制本次操作排障信息' : '复制排障信息给客服';
    get('sunoDownloadFolder').textContent = next.outputDirectory ? '保存位置：' + next.outputDirectory : '';
    get('sunoDownloadFolderHint').textContent = next.directoryMessage ||
      (busy() ? '本批歌曲统一保存到这里；如需更换，请先完成或取消下载。' :
        (next.directoryRemembered ? '已记住这个文件夹，下次打开继续使用。本批歌曲统一保存到这里。' :
          '本批歌曲统一保存到这里；选好后会记住，下次打开继续使用。'));
    get('sunoDownloadFolderHint').classList.toggle('folder-warning', !!next.directoryError);
    renderJobs(); controls();
    error(operationFailed() ? (next.message || '本次操作未能开始，请检查排障信息。') :
      (jobs().length ? actionError : (next.status === 'failed' ? (next.message || '下载未完成，请重试。') : actionError)));
    if (libraryBatch?.kind === 'download' && libraryBatch.wake) {
      const wake = libraryBatch.wake; libraryBatch.wake = null; wake();
    }
  }
  async function request(path, payload) {
    const mutation = payload !== undefined && ['start', 'retry-failed'].includes(path);
    const requestId = mutation ? Array.from(crypto.getRandomValues(new Uint8Array(16)),
      value => value.toString(16).padStart(2, '0')).join('') : '';
    const notAfter = mutation ? Date.now() + 60000 : 0;
    if (requestId) rememberRequest({id: requestId, path, notAfter});
    const controller = new AbortController();
    requests.add(controller);
    const timeout = setTimeout(() => controller.abort(), payload === undefined ? 8000 : 30000);
    let decoded = false;
    try {
    const query = path === 'status' && uncertainRequest ? '?requestId=' + uncertainRequest.id +
      (Number.isSafeInteger(uncertainRequest.notAfter) ? '&notAfter=' + uncertainRequest.notAfter : '') : '';
    const response = await fetch('/api/download/' + path + query, {
      method: payload === undefined ? 'GET' : 'POST', cache: 'no-store',
      signal: controller.signal,
      headers: {'Content-Type': 'application/json', 'X-Fengling-Download-Token': token},
      ...(payload === undefined ? {} : {body: JSON.stringify(payload)}),
      ...(requestId ? {headers: {'Content-Type': 'application/json', 'X-Fengling-Download-Token': token,
        'X-Fengling-Download-Request-Id': requestId, 'X-Fengling-Download-Not-After': String(notAfter)}} : {}),
    });
    const data = await response.json();
    if (!data || typeof data !== 'object' || Array.isArray(data)) throw new Error('invalid response');
    if (response.ok && data.ok !== false && ['status', 'start', 'retry-failed', 'cancel', 'cancel-all'].includes(path) &&
        (typeof data.status !== 'string' || typeof data.running !== 'boolean')) throw new Error('invalid state');
    decoded = true;
    if (requestId && data.errorCode === 'REQUEST_PENDING') {
      const waiting = new Error('未收到完整回执，正在核对后台状态，请勿重复点击。');
      waiting.uncertain = true;
      throw waiting;
    }
    if (requestId) rememberRequest(null);
    if (!response.ok || data.ok === false) {
      const failure = new Error(data.message || '下载请求未完成，请重试。');
      if ((path === 'start' || path === 'retry-failed') &&
          (data.failedBeforeStart || data.status === 'failed') && data.running === false &&
          typeof data.supportId === 'string' && data.supportId) failure.downloadState = data;
      throw failure;
    }
    return data;
    } catch (exc) {
      if (decoded) throw exc;
      const failure = new Error(payload === undefined ?
        '暂时无法读取下载进度，软件会继续核对；这不代表下载已失败或已保存。' :
        '未收到完整回执，正在核对后台状态，请勿重复点击。已保存的文件不会删除。');
      failure.uncertain = payload !== undefined;
      throw failure;
    } finally {
      clearTimeout(timeout); requests.delete(controller);
    }
  }
  function refreshSoon() {
    if (unloaded) return;
    clearTimeout(timer);
    if (polling || pending) { refreshAgain = true; return; }
    refreshAgain = false;
    timer = setTimeout(refresh, 0);
  }
  async function refresh() {
    clearTimeout(timer);
    if (unloaded) return;
    if (polling) { refreshAgain = true; return; }
    polling = true;
    const current = generation;
    try {
      if (!pending && !unloaded) {
        const next = await request('status');
        if (current === generation && !pending && !unloaded) {
          let receiptFailure = '';
          if (uncertainRequest && next.requestReceipt?.requestId === uncertainRequest.id && next.requestReceipt.state === 'done') {
            const result = next.requestReceipt.result;
            if (result && result.ok === false) receiptFailure = result.message || '后台已确认本次下载未开始，请查看排障信息。';
            rememberRequest(null);
          }
          if (uncertainRequest && Number.isSafeInteger(uncertainRequest.notAfter) &&
              next.requestReceipt?.requestId === uncertainRequest.id && next.requestReceipt.state === 'expired') {
            receiptFailure = '本次请求的等待窗口已结束，未自动重发。请先核对下方已有下载结果，再开始新下载；已保存文件不会删除。';
            rememberRequest(null);
          }
          disconnected = !!uncertainRequest;
          if (uncertainRequest) actionError = '尚未核对这次下载的回执，已暂停重复提交。请保留窗口，软件会继续只读检查；仍不恢复时可用一键自检联系客服。';
          else if (receiptFailure) actionError = receiptFailure;
          else if (next.operationPending) actionError = '后台仍在准备下载，请稍候；不会重复提交。';
          else if (actionError.includes('正在核对后台状态') || actionError.includes('后台仍在准备下载') || actionError.includes('尚未核对这次下载')) actionError = '';
          render(next);
        }
      }
    } catch (_) {
      if (current === generation && !unloaded) {
        disconnected = true;
        stopQueuedWork('下载后台连接中断，后续任务已停止；请核对当前下载结果，不会自动重试。');
        error('暂时无法读取下载进度，请稍后重试；这不代表文件已保存。'); controls();
      }
    } finally {
      polling = false;
      if (!unloaded) timer = setTimeout(refresh, refreshAgain ? 0 : (busy() ? 700 : 2500));
      refreshAgain = false;
    }
  }
  async function act(operation) {
    if (pending || disconnected || unloaded) return;
    pending = true; generation += 1; controls();
    actionError = ''; error('');
    try {
      const result = await operation();
      if (unloaded) return;
      if (result && !result.cancelled && result.status) render(result);
    } catch (exc) {
      if (unloaded) return;
      if (exc.uncertain) { disconnected = true; refreshAgain = true; }
      if (exc.downloadState) render(exc.downloadState);
      actionError = exc.message || '操作未完成，请重试。'; error(actionError);
    } finally { pending = false; if (!unloaded) { controls(); if (refreshAgain) refreshSoon(); } }
  }
  function normalize(value) {
    if (value.length > 2048 || /[\s\\]/.test(value) || !/^https:\/\/(?:www\.)?suno\.com\//i.test(value)) return '';
    try {
      const url = new URL(value);
      if (url.protocol !== 'https:' || url.username || url.password || url.port ||
          !['suno.com', 'www.suno.com'].includes(url.hostname)) return '';
      const match = url.pathname.match(/^\/(song|s)\/([a-zA-Z0-9_-]{6,128})\/?$/i);
      return match ? 'https://suno.com/' + match[1].toLowerCase() + '/' + match[2] : '';
    } catch (_) { return ''; }
  }
  function validate(values) {
    const urls = values.map(value => value.trim()).filter(Boolean);
    if (!urls.length) throw new Error('请先粘贴至少一个 Suno 歌曲链接。');
    if (urls.length > maxBatch) throw new Error('一次最多下载 10 首，请分批添加；已有链接没有被覆盖。');
    const seen = new Set();
    values.forEach((raw, index) => {
      const value = raw.trim();
      if (!value) return;
      const key = normalize(value);
      if (!key) throw new Error('链接 ' + (index + 1) + ' 不是有效的 Suno 歌曲链接，请复制 https://suno.com/song/… 或 /s/… 链接。');
      if (seen.has(key)) throw new Error('链接 ' + (index + 1) + ' 与前面的歌曲链接重复，请保留一条；未开始下载。');
      seen.add(key);
    });
    return urls;
  }
  inputs.forEach((input, index) => input.addEventListener('paste', event => {
    const text = event.clipboardData?.getData('text');
    if (typeof text !== 'string' || !/[\r\n]/.test(text)) return;
    event.preventDefault();
    if (pending || busy() || disconnected || batchBusy()) return;
    const lines = text.split(/\r?\n|\r/).map(line => line.trim()).filter(Boolean);
    const values = inputs.map(field => field.value);
    const slots = [index, ...inputs.map((_, i) => i).filter(i => i !== index && !values[i].trim())];
    try {
      if (lines.length > slots.length) throw new Error('空位不足，一次最多 10 首。请先清空不需要的链接再粘贴；已有链接没有被覆盖。');
      lines.forEach((line, i) => { values[slots[i]] = line; });
      validate(values);
      inputs.forEach((field, i) => { field.value = values[i]; });
      actionError = ''; error('');
    } catch (exc) { actionError = exc.message; error(actionError); }
  }));
  // Only Windows renders this control. Never submit unrelated links already
  // typed into the download form and never call upload or recovery actions.
  get('historyRetryMp3Btn')?.addEventListener('click', () => {
    const item = historyItems.find(row => row.id === selectedHistoryId);
    if (!item || item.status !== 'success' || item.legacyImported || item.localDownloadStatus !== 'failed'
        || !item.songUrl || !normalize(item.songUrl)) return;
    switchTab('tabDownload');
    if (get('sunoDownloadStart').disabled || unloaded) {
      error('下载区暂不可用，请确认保存目录并等当前操作结束，再从历史中补下载。');
      return;
    }
    act(() => request('start', {urls: [item.songUrl], format: 'mp3'}));
  });
  get('sunoDownloadForm').addEventListener('submit', event => {
    event.preventDefault();
    if (busy() || pending || disconnected || batchBusy()) return;
    let urls;
    try { urls = validate(inputs.map(input => input.value)); }
    catch (exc) { actionError = exc.message; error(actionError); return; }
    act(() => request('start', {urls, format: get('sunoDownloadFormat').value}));
  });
  function cancelJob(job) {
    if (!job.jobId || !active(job) || job.phase === 'cancelling') return;
    if (libraryBatch?.kind === 'download') {
      libraryBatch.cancelOnlyJobId = job.jobId;
      stopQueuedWork('已请求取消这首并停止后续批次；当前批次的其他歌曲继续下载，请在下载区查看结果。');
      return;
    }
    act(() => request('cancel', {jobId: job.jobId}));
  }
  get('sunoDownloadCancel').addEventListener('click', () => {
    if (libraryBatch?.kind === 'download') {
      libraryBatch.cancelOnlyJobId = '';
      stopQueuedWork('已停止后续批次；当前批次以下载区的取消和保存结果为准。');
      return;
    }
    if (!busy()) return;
    if (jobs().length) act(() => request('cancel-all', {}));
    else cancelJob(state);
  });
  get('sunoDownloadRetryFailed').addEventListener('click', () => {
    if (busy() || batchBusy() || !counts().failed || Number(state.retryCooldownSeconds) > 0) return;
    act(() => request('retry-failed', {}));
  });
  get('sunoDownloadOpenFolder').addEventListener('click', () => {
    if (!get('sunoDownloadOpenFolder').disabled) act(() => request('open-folder', {}));
  });
  async function copySupport(jobId, button, latestOperation = false) {
    const data = await request('support', jobId ? {jobId} : (latestOperation ? {} : undefined));
    const text = data.supportText || '';
    if (!text) throw new Error('没有生成排障信息，请重试。');
    try { await navigator.clipboard.writeText(text); }
    catch (_) {
      const area = document.createElement('textarea');
      area.value = text; area.setAttribute('readonly', 'readonly');
      area.style.position = 'fixed'; area.style.opacity = '0';
      document.body.appendChild(area); area.select();
      const copied = document.execCommand('copy'); area.remove();
      if (!copied) throw new Error('自动复制失败，请使用一键自检或导出诊断报告。');
    }
    button.textContent = '已复制，粘贴给客服即可';
  }
  get('sunoDownloadCopySupport').addEventListener('click', () => {
    if (!hasSupport()) return;
    if (operationFailed()) {
      act(() => copySupport('', get('sunoDownloadCopySupport'), true));
      return;
    }
    const job = jobs().find(item => item.supportId && item.status === 'failed') || jobs().find(item => item.supportId);
    act(() => copySupport(job?.jobId, get('sunoDownloadCopySupport')));
  });
  get('sunoDownloadChooseFolder').addEventListener('click', () => {
    if (busy() || batchBusy() || !window.pywebview?.api?.choose_download_folder) return;
    act(async () => {
      const result = await window.pywebview.api.choose_download_folder();
      if (result.ok === false) throw new Error(result.message || '未能选择文件夹。');
      return result;
    });
  });
  if (libraryPanel) {
    get('sunoLibrarySync').addEventListener('click', () => syncLibrary(false));
    get('sunoLibraryMore').addEventListener('click', () => syncLibrary(true));
    get('sunoLibrarySearch').addEventListener('input', () => renderLibrary(library, true));
    get('sunoLibraryClearSearch').addEventListener('click', () => {
      get('sunoLibrarySearch').value = '';
      renderLibrary(library, true);
      get('sunoLibrarySearch').focus();
    });
    get('sunoLibraryCancel').addEventListener('click', async () => {
      if (!libraryPending && !library.loading) return;
      libraryEpoch += 1;
      try { const next = await libraryRequest('cancel', {}); if (!unloaded) renderLibrary(next); }
      catch (_) { if (!unloaded) get('sunoLibraryStatus').textContent = '正在核对停止状态，请稍候。'; }
      finally { if (!unloaded) refreshSoon(); }
    });
    get('sunoLibraryDownload').addEventListener('click', () => {
      downloadSelectedSongs();
    });
    for (const [id, action] of [
      ['sunoLibrarySelectAll', () => visibleSelectableSongs().forEach(song => librarySelected.add(song.id))],
      ['sunoLibrarySelectNone', () => librarySelected.clear()],
      ['sunoLibraryInvertSelection', () => visibleSelectableSongs().forEach(song => {
        if (librarySelected.has(song.id)) librarySelected.delete(song.id); else librarySelected.add(song.id);
      })],
    ]) {
      const button = get(id);
      if (button) button.addEventListener('click', () => {
        if (button.disabled) return;
        action(); libraryControls();
      });
    }
    get('sunoLibraryDeleteSelected')?.addEventListener('click', deleteSelectedSongs);
    get('sunoLibraryBatchStop')?.addEventListener('click', () => {
      if (!libraryBatch || libraryBatch.stopRequested) return;
      libraryBatch.cancelOnlyJobId = '';
      stopQueuedWork(libraryBatch.kind === 'delete' ? '已停止后续删除，已发出的这一首以核对结果为准；本地文件保留。' :
        '已停止后续批次；当前批次以下载区的取消和保存结果为准。');
      controls();
    });
    renderLibrary(library);
  }
  window.addEventListener('pywebviewready', controls);
  window.addEventListener('online', refreshSoon);
  window.addEventListener('offline', () => {
    disconnected = true;
    stopQueuedWork('网络已断开，后续任务已停止；当前操作仍需核对，不会自动重试。');
    controls();
  });
  document.addEventListener('visibilitychange', () => { if (!document.hidden) refreshSoon(); });
  const closePanel = () => {
    unloaded = true; generation += 1; clearTimeout(timer);
    stopQueuedWork('窗口已关闭，未提交的批次不会自动继续。');
    for (const controller of requests) controller.abort();
  };
  window.addEventListener('beforeunload', event => {
    if (libraryBatch) {
      // Cancellation of this browser prompt must leave the current UI alive.
      if (event) { event.preventDefault?.(); event.returnValue = '批量任务尚未完成；关闭后不会自动继续未提交的任务。'; }
      return;
    }
    closePanel();
  });
  window.addEventListener('pagehide', closePanel);
  controls(); refresh();
})();
