#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""切分兜底通道：2X/4X 整曲都被内容识别拦截后，片段级 escalation 阶梯上传 + Warp 还原。

链路（仅整曲双拦后触发，不影响快路）：
  1) 第一档：4X 变速 + 10 秒切分（变形更狠、段数更少、上传量更小，还能避开 429）；
  2) 被拦段 → 冷却重试 1 次（云端检测有波动，同一文件换个时间可能放行）；
  3) 仍被拦 → 该原始区间换 2X 细切（同一区间换速度换粒度）；
  4) 仍被拦 → 该区间回 4X 细切（比第一档更细的粒度）；
  5) 仍被拦 → 错位重切：切割点错开半段重切该区间（把钩子歌词劈到两段之间），
     每个区间错位限 1 次；
  6) 五档全部用尽才放弃该段、整单失败，报错精确到原始时间区间。
  风控约束：每个区间总尝试 ≤ MAX_ATTEMPTS_PER_INTERVAL 次；429 沿用 client 内置
  Retry-After 冷却。混合速度 + 混合粒度按各段实际速度拼时间线（实验已验证机制）。
  ⚠️ Warp marker 值必须相对 clip 自身起点（0 基）——2026-07-19 实验证实，
  写成绝对时间线节拍会让第 2 段起全部渲染为静音。1.1 的完成边界为：
  Full Song 状态 complete 且已有最终音频即不再误报失败；歌曲页真实可访问后才自动打开，
  Suno 索引较慢时显示“已生成、同步中”，避免客户重复上传。

本模块只被 fast_restore_mac 在双拦分支调用；不上传则不产生任何账号副作用。
"""
from __future__ import annotations

import copy
import json
import math
import os
import pathlib
import re
import subprocess
import platform_compat as compat
import time
import urllib.parse
import uuid
from typing import Any, Callable, Dict, List, Optional

import fast_restore_mac as fr

SLICE_SEC = 10.0          # 主切分粒度（变速域秒）
MIN_LAST_SEGMENT_SEC = 5.0  # 尾段短于此值并回上一段（规避 Suno 短段垫静音）
REFINE_PARTS = 2          # 被拦段细化份数（约 5 秒/段）
SILENCE_MIN_INTERIOR_SEC = 4.0   # 内部连续静音 ≥ 此值判失败
SILENCE_MAX_TRAILING_SEC = 3.0   # 结尾连续静音 > 此值判失败（固定上限，不能按歌曲比例放宽）
SILENCE_NEAR_SILENT_RATIO = 0.15  # 主体近静音窗口占比 ≥ 此值判失败

# ── [2026-07-20 阶梯升级] 片段级 escalation 阶梯参数 ──
PRIMARY_SPEED = 4.0       # 第一档速度：4X 变形更狠、段数更少、上传量更小
SECONDARY_SPEED = 2.0     # 换速度细切档使用的另一档速度
MAX_ATTEMPTS_PER_INTERVAL = 8   # 每个原始区间的总尝试上限（防 429 与账号风控）
RETRY_COOLDOWN_SEC = float(os.environ.get("SUNO_SLICE_RETRY_COOLDOWN_SEC", "20"))  # 档2冷却重试间隔


class SlicedFallbackError(RuntimeError):
    pass


def studio_project_url(project_id: str, title: str = "") -> str:
    """生成可交给登录助手精确定位的 Studio 工程链接。

    Suno 当前 Studio 地址本身始终是 /studio，不会把当前工程 ID 写进路径。
    因此把本次工程信息放在 URL fragment 中：Suno 服务器不会收到 fragment，
    登录助手在页面加载后据此打开刚保存的工程。未安装助手时仍会正常进入 Studio。
    """
    params = urllib.parse.urlencode({
        "project": str(project_id or "").strip(),
        "title": str(title or "").strip(),
    })
    return f"https://suno.com/studio#{params}"


def _log(u: Any, message: str) -> None:
    u.log(message)


# ────────────────────────── 切片规划与切割 ──────────────────────────

def plan_slices(content_sec: float, slice_sec: float = SLICE_SEC) -> List[tuple[float, float]]:
    """把变速域 content_sec 切成 slice_sec 一段；尾段 < MIN_LAST_SEGMENT_SEC 并回上一段。"""
    content = max(0.01, float(content_sec))
    n_full = int(math.floor(content / slice_sec))
    remainder = content - n_full * slice_sec
    bounds: List[tuple[float, float]] = []
    pos = 0.0
    for _ in range(n_full):
        bounds.append((pos, min(content, pos + slice_sec)))
        pos += slice_sec
    if remainder >= MIN_LAST_SEGMENT_SEC or not bounds:
        if remainder > 0.05:
            bounds.append((pos, content))
    elif remainder > 0.05:
        prev_start = bounds.pop()[0]
        bounds.append((prev_start, content))
    return bounds


def refine_bounds(a: float, b: float, parts: int = REFINE_PARTS) -> List[tuple[float, float]]:
    """被拦段等分为 parts 份。"""
    step = (float(b) - float(a)) / max(1, int(parts))
    return [(a + i * step, a + (i + 1) * step) for i in range(int(parts))]


def cut_audio(u: Any, src_wav: pathlib.Path, out_path: pathlib.Path, offset_sec: float, duration_sec: float) -> float:
    """从已变速的 wav 精确切出一段，返回实测时长。"""
    proc = subprocess.run(
        [u.find_ffmpeg(), "-y", "-hide_banner", "-loglevel", "error",
         "-ss", f"{offset_sec:.6f}", "-t", f"{duration_sec:.6f}", "-i", str(src_wav),
         "-acodec", "pcm_s16le", "-ar", "44100", "-ac", "2", str(out_path)], **compat.no_window_kwargs(),
        capture_output=True)
    if proc.returncode != 0 or not out_path.exists():
        detail = (proc.stderr or b"").decode("utf-8", errors="ignore")[-300:]
        raise SlicedFallbackError(f"切分兜底切片失败：{detail}")
    return fr._probe_duration(u, out_path)


def _segment_record(idx: int, path: pathlib.Path, a: float, dur: float, speed: float, refined_from: str = "") -> Dict[str, Any]:
    return {
        "index": idx, "path": str(path), "fileName": path.name,
        "srcStartSec": round(a, 6), "srcEndSec": round(a + dur, 6),
        "spedDurationSec": round(dur, 6),
        "timelineStartSec": round(a * speed, 6),
        "timelineEndSec": round((a + dur) * speed, 6),
        "timelineDurationSec": round(dur * speed, 6),
        "speed": float(speed),
        "refinedFrom": refined_from,
        "upload": None,
    }


# ────────────────────────── 逐段上传（片段级 escalation 阶梯） ──────────────────────────

def _to_backend_segment(u: Any, rec: Dict[str, Any]) -> Any:
    return u.Segment(
        index=rec["index"], path=pathlib.Path(rec["path"]), fileName=rec["fileName"],
        srcStartSec=rec["srcStartSec"], srcEndSec=rec["srcEndSec"],
        timelineStartSec=rec["timelineStartSec"], timelineEndSec=rec["timelineEndSec"],
        duration=rec["timelineDurationSec"], fadeInSec=0.0, fadeOutSec=0.0,
    )


def _upload_record(u: Any, client: Any, rec: Dict[str, Any], total: int) -> None:
    row = u.try_upload_once(client, _to_backend_segment(u, rec), total, attempts=1, submit_gate=None)
    if not row.get("clipId"):
        raise SlicedFallbackError(f"切分兜底第 {rec['index']} 段上传后 Suno 未返回 clipId")
    rec["upload"] = {"status": "ok", "clipId": row.get("clipId"), "uploadId": row.get("uploadId")}


def _ensure_preproc(u: Any, src: pathlib.Path, out_dir: pathlib.Path, speed: float, cache: Dict[str, pathlib.Path]) -> pathlib.Path:
    """按需生成/复用某档速度的整曲变速文件（阶梯各档共用，文件名即缓存键）。"""
    key = f"{float(speed):.2f}"
    if key in cache and pathlib.Path(cache[key]).exists():
        return pathlib.Path(cache[key])
    safe = re.sub(r"[^a-zA-Z0-9_.-]+", "_", src.stem)[:48] or "song"
    path = out_dir / f"{safe}_preproc_spd{float(speed):.2f}x.wav"
    if not path.exists():
        path, _content = fr.preprocess_restore(u, src, out_dir, float(speed), 0)
    cache[key] = pathlib.Path(path)
    return pathlib.Path(path)


def _cut_interval_children(
    u: Any,
    parent: Dict[str, Any],
    T1: float,
    T2: float,
    speed: float,
    preproc_path: pathlib.Path,
    mode: str,
    counter: List[int],
) -> List[Dict[str, Any]]:
    """把原始区间 [T1,T2] 按指定速度的重切方式切出子段。
    mode="split2"：对半切（变速域短于 2×MIN_LAST 时退化为整段一枚 = 只换速度不换粒度）；
    mode="offset2"：错位重切，切割点错开半段（25%/75%），把钩子歌词劈到两段之间；
      区间太短（错位的短边 < MIN_LAST）返回空列表表示该档不可用。"""
    l_sped = (float(T2) - float(T1)) / float(speed)
    if mode == "split2":
        if l_sped >= 2 * MIN_LAST_SEGMENT_SEC:
            mid = (float(T1) + float(T2)) / 2.0
            cuts = [(float(T1), mid), (mid, float(T2))]
        else:
            cuts = [(float(T1), float(T2))]
    elif mode == "offset2":
        if l_sped * 0.25 < MIN_LAST_SEGMENT_SEC:
            return []
        boundary = float(T1) + (float(T2) - float(T1)) * 0.25
        cuts = [(float(T1), boundary), (boundary, float(T2))]
    else:
        raise ValueError(f"unknown cut mode: {mode}")
    parent_stem = pathlib.Path(str(parent["path"])).stem
    children: List[Dict[str, Any]] = []
    for (c1, c2) in cuts:
        counter[0] += 1
        sub_path = pathlib.Path(str(parent["path"])).with_name(f"{parent_stem}_r{counter[0]}.wav")
        a_sped = float(c1) / float(speed)
        dur = cut_audio(u, preproc_path, sub_path, a_sped, (float(c2) - float(c1)) / float(speed))
        child = _segment_record(0, sub_path, a_sped, dur, float(speed), refined_from=str(parent["fileName"]))
        children.append(child)
    return children


def _upload_with_ladder(
    u: Any,
    client: Any,
    parent: Dict[str, Any],
    total: int,
    src: pathlib.Path,
    out_dir: pathlib.Path,
    preproc_cache: Dict[str, pathlib.Path],
    save: Callable[[], None],
) -> tuple[List[Dict[str, Any]], List[str], int]:
    """单个原始区间的五档阶梯。返回 (覆盖该区间的成功段列表, 决策轨迹, 尝试次数)。
    全部用尽则抛 SlicedFallbackError（报清原始时间区间）。"""
    T1 = float(parent["timelineStartSec"])
    T2 = float(parent["timelineEndSec"])
    base = float(parent.get("speed") or PRIMARY_SPEED)
    other = SECONDARY_SPEED if abs(base - PRIMARY_SPEED) < 0.01 else PRIMARY_SPEED
    attempts = [0]
    trail: List[str] = []

    def try_one(rec: Dict[str, Any], label: str) -> Optional[bool]:
        if attempts[0] >= MAX_ATTEMPTS_PER_INTERVAL:
            trail.append(f"{label}:skipped_budget")
            return None
        attempts[0] += 1
        try:
            _upload_record(u, client, rec, total)
        except Exception as exc:
            if u.is_auth_error(exc):
                raise
            if not fr._is_intercept_error(u, exc):
                raise  # 非拦截错误（网络/限流等）：直接上抛，不消耗阶梯档位
            trail.append(f"{label}:rejected")
            return False
        trail.append(f"{label}:ok")
        return True

    # 档1：原段（第一档 4X 10s）直传
    if try_one(parent, f"spd{base:.0f}x_slice"):
        return [parent], trail, attempts[0]
    # 档2：冷却后原样重试 1 次（云端检测有波动）
    _log(u, f"[切分兜底] 第 {parent['index']} 段（原始 {T1:.0f}-{T2:.0f} 秒）被内容识别拦截，冷却 {RETRY_COOLDOWN_SEC:.0f} 秒后原样重试 1 次")
    time.sleep(RETRY_COOLDOWN_SEC)
    if try_one(parent, "cooldown_retry"):
        return [parent], trail, attempts[0]
    counter = [0]
    # 档3：换速度细切（同一区间换速度换粒度）；档4：回本源速度细切（比第一档更细）
    for step_speed, tag in ((other, f"spd{other:.0f}x_split"), (base, f"spd{base:.0f}x_split")):
        if attempts[0] >= MAX_ATTEMPTS_PER_INTERVAL:
            break
        preproc = _ensure_preproc(u, src, out_dir, step_speed, preproc_cache)
        children = _cut_interval_children(u, parent, T1, T2, step_speed, preproc, "split2", counter)
        if not children:
            continue
        _log(u, f"[切分兜底] 第 {parent['index']} 段（原始 {T1:.0f}-{T2:.0f} 秒）换 {step_speed:.0f}X 细切为 {len(children)} 段再传")
        step_ok = True
        for child in children:
            if try_one(child, tag) is True:
                save()
                continue
            step_ok = False
            break
        if step_ok:
            return children, trail, attempts[0]
    # 档5：错位重切（切割点错开半段，每个区间限 1 次）
    if attempts[0] < MAX_ATTEMPTS_PER_INTERVAL:
        preproc = _ensure_preproc(u, src, out_dir, other, preproc_cache)
        children = _cut_interval_children(u, parent, T1, T2, other, preproc, "offset2", counter)
        if children:
            _log(u, f"[切分兜底] 第 {parent['index']} 段（原始 {T1:.0f}-{T2:.0f} 秒）错位重切（切割点错开半段）最后一搏")
            step_ok = True
            for child in children:
                if try_one(child, "offset_recut") is True:
                    save()
                    continue
                step_ok = False
                break
            if step_ok:
                return children, trail, attempts[0]
    raise SlicedFallbackError(
        f"切分兜底失败：第 {parent['index']} 段（原始时间 {T1:.0f}-{T2:.0f} 秒）"
        f"阶梯全部档位用尽（尝试 {attempts[0]} 次：{' → '.join(trail) or '无'}），仍被内容识别拦截，整首放弃。"
        "可稍后重试，或改用其他音频。"
    )


def upload_slices(
    u: Any,
    client: Any,
    segments: List[Dict[str, Any]],
    preprocessed: pathlib.Path,
    speed: float,
    save: Callable[[], None],
    src: Optional[pathlib.Path] = None,
    out_dir: Optional[pathlib.Path] = None,
) -> Dict[str, Any]:
    """逐段走阶梯：4X整段 → 冷却重试 → 换速细切 → 本源细切 → 错位重切（每区间≤8次）。
    返回统计；segments 原地更新（被拦段可能被其子段替换）。异常即整首失败。"""
    retried: List[int] = []
    refined: List[int] = []
    trails: Dict[str, List[str]] = {}
    preproc_cache: Dict[str, pathlib.Path] = {f"{float(speed):.2f}": pathlib.Path(preprocessed)}
    idx = 0
    while idx < len(segments):
        rec = segments[idx]
        if (rec.get("upload") or {}).get("status") == "ok":
            idx += 1
            continue
        rec.setdefault("speed", float(speed))
        if src is None or out_dir is None:
            raise SlicedFallbackError("切分兜底阶梯需要 src 与 out_dir（用于按档生成变速文件）")
        parent_index = int(rec["index"])
        replacement, trail, attempts = _upload_with_ladder(
            u, client, rec, len(segments), pathlib.Path(src), pathlib.Path(out_dir), preproc_cache, save
        )
        trails[str(parent_index)] = trail
        if any(str(t).startswith("cooldown_retry") for t in trail):
            retried.append(parent_index)
        if len(replacement) > 1 or (replacement and replacement[0] is not rec):
            refined.append(parent_index)
        segments[idx:idx + 1] = replacement
        for k in range(idx, len(segments)):
            segments[k]["index"] = k + 1
        save()
        idx += len(replacement)
    return {
        "retriedSegments": retried,
        "refinedSegments": refined,
        "segmentCount": len(segments),
        "ladderTrails": trails,
    }


# ────────────────────────── 混合粒度 Warp 拼装（marker 必须 clip 相对 0 基） ──────────────────────────

def build_multi_clip_state(u: Any, project: Dict[str, Any], segments: List[Dict[str, Any]], bpm: float, subdivisions: int) -> tuple[Dict[str, Any], float]:
    state = copy.deepcopy(project.get("state")) if isinstance(project, dict) and isinstance(project.get("state"), dict) else u.load_template_state()
    bps = float(bpm) / 60.0
    timing = dict(state.get("timing") or {})
    timing.update({"type": "manual", "bps": bps, "lockBPS": True})
    timing.setdefault("firstBeatSeconds", 0.0)
    timing.setdefault("bpsAutomation", [])
    state["timing"] = timing
    base_track = next((t for t in state.get("tracks", []) if t.get("type") == "audio"), (state.get("tracks") or [None])[0])
    if not base_track:
        raise SlicedFallbackError("Studio 工程没有可用音轨")
    track = copy.deepcopy(base_track)
    track["clips"] = []
    track["solo"] = False
    track["mute"] = False
    track["arm"] = False
    track.pop("takeLanes", None)
    track.pop("clipCreationIntents", None)
    registry: Dict[str, Any] = {}
    clips: List[Dict[str, Any]] = []
    for rec in segments:
        start_b = float(rec["timelineStartSec"]) * bps
        end_b = float(rec["timelineEndSec"]) * bps
        content = float(rec["spedDurationSec"])
        timeline_len = end_b / bps - start_b / bps
        marker_hash = "warp_" + uuid.uuid4().hex
        # marker 值相对 clip 自身起点（0 基）。绝对节拍会让该段渲染为静音（2026-07-19 实测）。
        markers = fr.build_dense_warp_markers(content, timeline_len, bps, subdivisions)
        clip = {
            "type": "audio", "streaming": False, "name": rec["fileName"], "color": "#02AF4A",
            "amplitude": 1, "transposition": 0, "readStartBeats": 0,
            "fadeInBeats": 0, "fadeOutBeats": 0, "fadeInCurve": 1, "fadeOutCurve": 1,
            "startBeats": round(start_b, 6), "endBeats": round(end_b, 6),
            "loop": {"startBeats": 0, "endBeats": round(content * bps, 6), "enabled": False},
            "warp": {"enabled": True, "awaitingAnalysis": False, "markersHash": marker_hash},
            "id": str(uuid.uuid4()), "clipId": rec["upload"]["clipId"], "uploadId": None,
            "mute": False, "reversed": False, "awaitingContentAlignment": False,
        }
        clips.append(clip)
        registry[marker_hash] = markers
    track["clips"] = clips
    state["tracks"] = [track]
    state["markersRegistry"] = registry
    total_beats = max(float(r["timelineEndSec"]) for r in segments) * bps
    state["selection"] = {**(state.get("selection") or {}), "focusedArea": "timeline", "focusedTrackId": track.get("id")}
    if isinstance(state.get("loop"), dict):
        state["loop"].update({"startBeats": 0, "endBeats": max(8, total_beats), "enabled": False})
    return state, total_beats


# ────────────────────────── 本机静音自检 ──────────────────────────

def local_silence_check(u: Any, audio_path: pathlib.Path, duration_sec: float) -> Dict[str, Any]:
    """对渲染产物做静音体检：内部长静音 / 后段无声 / 主体近静音占比。
    只读本地文件，不触网。返回判定与证据。"""
    ffmpeg = u.find_ffmpeg()
    proc = subprocess.run(
        [ffmpeg, "-hide_banner", "-i", str(audio_path),
         "-af", "silencedetect=n=-45dB:d=0.8", "-f", "null", "-"], **compat.no_window_kwargs(),
        capture_output=True, text=True)
    silences: List[Dict[str, float]] = []
    for line in (proc.stderr or "").splitlines():
        if "silence_start:" in line:
            silences.append({"start": float(line.split("silence_start:")[1].split()[0])})
        elif "silence_end:" in line and silences and "end" not in silences[-1]:
            parts = line.split("silence_end:")[1].split("|")
            silences[-1]["end"] = float(parts[0].split()[0])
            silences[-1]["duration"] = float(parts[1].replace("silence_duration:", "").strip())
    total = float(duration_sec)
    for s in silences:
        if "end" not in s:
            s["end"] = total
            s["duration"] = total - s["start"]
    interior = [s for s in silences if s["duration"] >= SILENCE_MIN_INTERIOR_SEC and s["end"] < total - 1.0]
    trailing = [
        s for s in silences
        if s["end"] >= total - 0.5 and float(s.get("duration") or 0.0) > SILENCE_MAX_TRAILING_SEC
    ]
    near_silent_ratio = 0.0
    envelope_ok = True
    if u.np is not None:
        mono = audio_path.with_name(audio_path.stem + "_silence_22k.wav")
        proc2 = subprocess.run(
            [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", str(audio_path),
             "-ac", "1", "-ar", "22050", "-acodec", "pcm_s16le", str(mono)], **compat.no_window_kwargs(), capture_output=True)
        if proc2.returncode == 0 and mono.exists():
            np = u.np
            arr, rate, _ch = u._read_wav_np(mono)
            x = arr.astype(np.float64).reshape(-1)
            if x.size > rate:
                hop = int(rate * 0.05)
                win = int(rate * 0.1)
                n = max(1, (len(x) - win) // hop)
                rms = np.array([float(np.sqrt(np.mean(x[i * hop:i * hop + win] ** 2))) for i in range(n)])
                peak = float(np.max(rms))
                core = rms[int(len(rms) * 0.02): max(int(len(rms) * 0.02) + 1, int(len(rms) * 0.98))]
                near_silent_ratio = float(np.mean(core < 0.02 * peak)) if core.size and peak > 0 else 1.0
            try:
                mono.unlink()
            except Exception:
                pass
        else:
            envelope_ok = False
    reasons: List[str] = []
    if interior:
        reasons.append(f"成品内部存在 {len(interior)} 处 ≥{SILENCE_MIN_INTERIOR_SEC:.0f} 秒的静音（最早 {interior[0]['start']:.1f} 秒起）")
    if trailing:
        reasons.append(f"成品从 {trailing[0]['start']:.1f} 秒起到结尾没有声音")
    if near_silent_ratio >= SILENCE_NEAR_SILENT_RATIO:
        reasons.append(f"成品主体 {near_silent_ratio * 100:.0f}% 的时间近乎无声")
    return {
        "ok": not reasons,
        "reasons": reasons,
        "silences": [{"start": round(s["start"], 2), "end": round(s["end"], 2), "duration": round(s["duration"], 2)} for s in silences[:20]],
        "nearSilentRatio": round(near_silent_ratio, 4),
        "envelopeAnalyzed": envelope_ok and u.np is not None,
        "durationSec": round(total, 3),
    }


def _download_render_audio(u: Any, audio_url: str, out_path: pathlib.Path, attempts: int = 3) -> Optional[pathlib.Path]:
    import urllib.request
    last_exc: Optional[Exception] = None
    for attempt in range(1, max(1, int(attempts)) + 1):
        try:
            req = urllib.request.Request(audio_url, headers={"User-Agent": "Mozilla/5.0"})
            temp_path = out_path.with_suffix(out_path.suffix + ".part")
            with urllib.request.urlopen(req, timeout=120) as resp, open(temp_path, "wb") as fh:
                while True:
                    chunk = resp.read(1 << 20)
                    if not chunk:
                        break
                    fh.write(chunk)
            if temp_path.exists() and temp_path.stat().st_size > 0:
                os.replace(temp_path, out_path)
                return out_path
            raise RuntimeError("下载文件为空")
        except Exception as exc:
            last_exc = exc
            try:
                out_path.with_suffix(out_path.suffix + ".part").unlink()
            except FileNotFoundError:
                pass
            if attempt < max(1, int(attempts)):
                time.sleep(min(4.0, float(attempt)))
    _log(u, f"[切分兜底] 渲染音频下载失败（已重试，无法完成声音完整性校验）：{last_exc}")
    return None


# ────────────────────────── 主流程 ──────────────────────────

def run(
    u: Any,
    args: Any,
    client: Any,
    src: pathlib.Path,
    out_dir: pathlib.Path,
    title: str,
    stage: Dict[str, Any],
    save_stage: Callable[[], None],
    original_sec: float,
    bpm: float,
    started: float,
) -> Dict[str, Any]:
    """2X/4X 双拦后的切分兜底全流程（片段级阶梯）。成功返回与 fast_restore 同构的 summary。"""
    # [2026-07-20 直切模式] entryMode 溯源：force-slice=直切构建直进阶梯；
    # ladder-after-rejection=整曲双拦后兜底（默认）。写入 summary 与 manifest 供历史记录标注。
    entry_mode = str(stage.get("entryMode") or "ladder-after-rejection")
    speed = PRIMARY_SPEED  # [2026-07-20 阶梯升级] 第一档 4X：变形更狠、段数更少、上传量更小
    subdivisions = int(getattr(args, "warp_subdivisions", 16) or 16)
    sliced = stage.get("sliced") if isinstance(stage.get("sliced"), dict) else {}
    segments = sliced.get("segments") if isinstance(sliced.get("segments"), list) else []

    # 1) 复用/生成第一档 4X 变速成品并切片；续传的旧段缺 speed 字段时按旧档 2X 处理
    preproc_cache: Dict[str, pathlib.Path] = {}
    preprocessed = _ensure_preproc(u, src, out_dir, speed, preproc_cache)
    content_sec = fr._probe_duration(u, preprocessed)
    for old_rec in segments:
        old_rec.setdefault("speed", SECONDARY_SPEED)
    if not segments:
        for i, (a, b) in enumerate(plan_slices(content_sec, SLICE_SEC), start=1):
            seg_path = out_dir / f"slice_{i:02d}.wav"
            dur = cut_audio(u, preprocessed, seg_path, a, b - a)
            segments.append(_segment_record(i, seg_path, a, dur, speed))
        _log(u, f"[切分兜底] 第一档 {speed:.0f}X 已按 {SLICE_SEC:.0f} 秒切成 {len(segments)} 段，逐段走阶梯上传")
        sliced["segments"] = segments
        stage["sliced"] = sliced
        save_stage()

    # 2) 逐段阶梯上传（冷却重试 → 换速细切 → 本源细切 → 错位重切，每区间 ≤8 次）
    stats = upload_slices(
        u, client, segments, preprocessed, speed,
        save=lambda: (stage.__setitem__("sliced", sliced), save_stage()),
        src=src, out_dir=out_dir,
    )
    if stats.get("retriedSegments") or stats.get("refinedSegments"):
        _log(u, f"[切分兜底] 阶梯处置：冷却重试过 {stats.get('retriedSegments')} 段，换速/细切/错位救回 {stats.get('refinedSegments')} 段")
    sliced["ladderTrails"] = stats.get("ladderTrails") or {}
    stage["sliced"] = sliced
    save_stage()
    _log(u, f"[切分兜底] 全部 {len(segments)} 段上传通过，开始拼装 Studio 工程")

    # 3) 建工程 + 混合粒度 Warp 拼装 + Full Song。1.2 的完成边界是最终
    # 歌曲页已经生成；Library 的展示延迟不参与成功判定。
    project_id = str(sliced.get("projectId") or "")
    if not project_id:
        project_id = u.create_project(client, title)
        sliced["projectId"] = project_id
        stage["sliced"] = sliced
        save_stage()
    project = client.api("GET", f"/api/studio/project/{project_id}")
    u.write_json(out_dir / "sliced_project_before_restore.json", project)
    state, total_beats = build_multi_clip_state(u, project, segments, bpm, subdivisions)
    bps = float(bpm) / 60.0
    payload = {"project_id": project_id, "state": state, "title": title or "Untitled Project"}
    u.write_json(out_dir / "sliced_save_project_payload.json", payload)
    save = client.api("POST", "/api/studio/save-project", payload, timeout=120)
    u.write_json(out_dir / "sliced_save_project_response.json", save)
    version_id = save.get("version_id") if isinstance(save, dict) else None
    saved_project_id = str(save.get("id") or project_id) if isinstance(save, dict) else project_id
    if saved_project_id != project_id:
        raise SlicedFallbackError("Studio 工程保存结果与本次工程不一致，请重试")
    project_url = studio_project_url(project_id, title)
    _log(u, "[进度] Studio 工程已保存，正在生成最终歌曲并确认进入作品库")
    render_resp, final_clip = u.export_full_song_to_library(
        client=client,
        state=state,
        title=title,
        project_id=project_id,
        version_id=version_id,
        start_beats=0,
        end_beats=total_beats,
        bps=bps,
        out_dir=out_dir,
        file_prefix="sliced_render",
        log_prefix="最终歌曲",
        require_library=True,
    )
    render_id = str(render_resp.get("id") or "") if isinstance(render_resp, dict) else ""
    final = dict(final_clip) if isinstance(final_clip, dict) else {}
    library_status = str(final.pop("_fengling_library_export_status", "confirmed") or "confirmed")
    audio_url = str(final.get("audio_url") or "").strip()
    if not render_id or str(final.get("status") or "").lower() != "complete" or not audio_url:
        raise SlicedFallbackError("最终歌曲页面没有生成完成，请稍后选择同一文件继续")
    song_url_candidate = f"https://suno.com/song/{render_id}"
    song_url = song_url_candidate if library_status == "confirmed" else ""
    if song_url:
        _log(u, "[完成] 最终歌曲页面已确认，正在自动打开")
    else:
        _log(u, "[完成] 最终作品已生成，Suno 正在同步歌曲页面，无需重新上传")

    summary = {
        "workflow": "fast_restore_sliced", "slicedFallback": True,
        "entryMode": entry_mode,
        "forceSliceUpload": entry_mode == "force-slice",
        "workDir": str(out_dir), "sourcePath": str(src),
        "projectId": project_id,
        "versionId": version_id,
        "projectSaved": True,
        "projectUrl": project_url,
        "clipCount": len(segments), "totalSeconds": round(original_sec, 3), "skippedCount": 0,
        "restoreSpeed": speed, "contentDurationSec": round(content_sec, 3),
        "detectedBpm": bpm, "renderId": render_id, "status": "complete",
        "audioUrl": audio_url, "localAudioPath": None,
        "libraryExportStatus": library_status,
        "resultPageConfirmed": bool(song_url),
        "segmentCount": stats.get("segmentCount"),
        "retriedSegments": stats.get("retriedSegments"),
        "refinedSegments": stats.get("refinedSegments"),
        "sliceLadder": {
            "primarySpeed": PRIMARY_SPEED,
            "secondarySpeed": SECONDARY_SPEED,
            "maxAttemptsPerInterval": MAX_ATTEMPTS_PER_INTERVAL,
            "entryMode": entry_mode,
            "trails": stats.get("ladderTrails") or {},
        },
        "songUrl": song_url,
        "songUrlCandidate": song_url_candidate,
        "elapsedSeconds": round(time.time() - started, 3),
        "apiMetrics": client.metrics_snapshot(),
    }
    stage.update({"stage": "done", "projectId": project_id, "renderId": render_id})
    save_stage()
    u.write_json(out_dir / "SUCCESS_SUMMARY.json", summary)
    if song_url and os.environ.get("SUNO_NO_BROWSER_ON_UPLOAD", "0") != "1":
        u.open_url(song_url)
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    return summary
