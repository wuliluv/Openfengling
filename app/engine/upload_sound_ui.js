// Local-only completion chime. Never infer success from progress or old history.
(() => {
  'use strict';
  const setting = document.getElementById('uploadSoundEnabled');
  let audio = null, observed = new Set(), sounded = new Set(), stemSounded = new Set();
  let storage;
  try {
    storage = window.localStorage;
    if (setting) setting.checked = storage.getItem('fengling-upload-sound') !== 'off';
    const saved = JSON.parse(storage.getItem('fengling-upload-sounded') || '[]');
    if (Array.isArray(saved)) sounded = new Set(saved.filter(x => typeof x === 'string').slice(-100));
    const stemSaved = JSON.parse(storage.getItem('fengling-stem-sounded') || '[]');
    if (Array.isArray(stemSaved)) stemSounded = new Set(stemSaved.filter(x => typeof x === 'string').slice(-100));
  } catch (_) {}
  const enabled = () => !setting || setting.checked;
  async function prime() {
    if (!enabled()) return;
    try {
      const Audio = window.AudioContext || window.webkitAudioContext;
      if (!audio && Audio) audio = new Audio();
      if (audio && audio.state === 'suspended') await audio.resume();
    } catch (_) {}
  }
  document.addEventListener('pointerdown', prime, {capture: true});
  document.addEventListener('keydown', prime, {capture: true});
  if (setting) setting.addEventListener('change', () => {
    try { storage.setItem('fengling-upload-sound', enabled() ? 'on' : 'off'); } catch (_) {}
    if (enabled()) prime();
  });
  function chime() {
    if (!audio || audio.state !== 'running') return;
    // Quiet two-note confirmation, generated on-device; no external audio URL.
    for (const [offset, frequency] of [[0, 659.25], [0.18, 880]]) {
      const note = audio.createOscillator(), gain = audio.createGain();
      const start = audio.currentTime + offset;
      note.frequency.value = frequency;
      gain.gain.setValueAtTime(0, start);
      gain.gain.linearRampToValueAtTime(0.12, start + 0.015);
      gain.gain.exponentialRampToValueAtTime(0.001, start + 0.3);
      note.connect(gain); gain.connect(audio.destination);
      note.onended = () => { note.disconnect(); gain.disconnect(); };
      note.start(start); note.stop(start + 0.32);
    }
  }
  function remember(id) {
    if (typeof id !== 'string' || !id || id.length > 100) return;
    observed.add(id); observed = new Set([...observed].slice(-100));
  }
  async function claimAndChime(id) {
    // localStorage cannot arbitrate simultaneous tabs. Only a grant from the
    // task's backend lock permits playback; no response means no chime/retry.
    let timeout;
    try {
      const controller = new AbortController();
      timeout = setTimeout(() => controller.abort(), 3000);
      const response = await fetch('/api/upload/sound-claim', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({notificationId: id}), signal: controller.signal
      });
      if (!response.ok) return;
      const result = await response.json();
      if (result.ok === true && result.granted === true && enabled()) chime();
    } catch (_) {
      // Audio/network failure is cosmetic, never an upload failure.
    } finally { clearTimeout(timeout); }
  }
  async function stemReady(key, claim) {
    // 分轨完成（#57）：和上传共用同一个开关和同一段两声轻提示。调用方已确认是本页面
    // 亲自提交、并看着它从处理中变成已完成；最后由后台领取接口决定只响一次。
    if (typeof key !== 'string' || !/^[0-9a-f]{16}:[0-9a-f]{12}$/.test(key) || typeof claim !== 'function') return;
    if (stemSounded.has(key) || !enabled() || !audio || audio.state !== 'running') return;
    stemSounded.add(key);
    stemSounded = new Set([...stemSounded].slice(-100));
    try { storage.setItem('fengling-stem-sounded', JSON.stringify([...stemSounded])); } catch (_) {}
    try {
      if ((await claim()) === true && enabled()) chime();
    } catch (_) {
      // Audio/network failure is cosmetic, never a stem failure.
    }
  }
  window.FenglingUploadSound = {stemReady, submitted(receipt) {
    // Only the successful start response identifies a task started by this page.
    // A click, a global job, or an old history row is not a submission receipt.
    if (receipt && receipt.ok === true) remember(receipt.notificationId);
  }, observe(job) {
    const id = job && job.notificationId;
    if (typeof id !== 'string' || !id || id.length > 100) return;
    if (job.running) { remember(id); return; }
    if ((job.code === 0 || job.code == null) && !job.finalStatus) return;
    if (!observed.delete(id) || sounded.has(id) || job.code !== 0 || job.finalStatus !== 'success') return;
    if (!enabled() || !audio || audio.state !== 'running') return;
    sounded.add(id);
    sounded = new Set([...sounded].slice(-100));
    try { storage.setItem('fengling-upload-sounded', JSON.stringify([...sounded])); } catch (_) {}
    void claimAndChime(id);
  }};
})();
