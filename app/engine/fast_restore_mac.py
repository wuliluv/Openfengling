#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Mac 智能整曲上传：2X 上传，内容拦截时 4X 回退，再用 Studio Warp 恢复。"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import pathlib
import re
import subprocess
import platform_compat as compat
import tempfile
import time
import uuid
from typing import Any, Dict, Optional


def _log(u: Any, message: str) -> None:
    u.log(message)


def _probe_duration(u: Any, path: pathlib.Path) -> float:
    """读取音频时长，不依赖客户电脑安装 ffprobe/Homebrew。

    正式 App 一直只内置 ffmpeg。旧实现找不到同目录 ffprobe 时会退回裸命令
    ``ffprobe``，在开发机上因为 Homebrew 恰好存在而通过，干净客户机则直接
    FileNotFoundError。现在优先使用可选的同目录 ffprobe；没有时用已随 App
    打包的 ffmpeg 完整解码到 null，并从 progress 输出取得最终时长。
    """
    if path.suffix.lower() == ".wav":
        try:
            return float(u.wav_duration(path))
        except Exception:
            pass
    ffmpeg = pathlib.Path(u.find_ffmpeg())
    ffprobe = ffmpeg.with_name(compat.exe_name("ffprobe"))
    if ffprobe.is_file() and os.access(ffprobe, os.X_OK):
        proc = subprocess.run(
            [str(ffprobe), "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", str(path)], **compat.no_window_kwargs(),
            capture_output=True,
            text=True,
        )
        try:
            value = float((proc.stdout or "").strip())
        except Exception:
            value = 0.0
        if proc.returncode == 0 and value > 0:
            return value

    # ffmpeg 的 -progress 是机器可读格式；out_time 使用 HH:MM:SS.microseconds。
    # 完整解码也能同时确认音频流真实可读，避免只相信容器头里的错误时长。
    try:
        proc = subprocess.run(
            [str(ffmpeg), "-nostdin", "-v", "error", "-i", str(path),
             "-map", "0:a:0", "-f", "null", "-", "-progress", "pipe:1", "-nostats"], **compat.no_window_kwargs(),
            capture_output=True,
            text=True,
        )
    except FileNotFoundError as exc:
        raise RuntimeError("软件安装包缺少音频处理组件 ffmpeg，请重新安装最新版") from exc

    value = 0.0
    for line in (proc.stdout or "").splitlines():
        if not line.startswith("out_time="):
            continue
        raw = line.split("=", 1)[1].strip()
        try:
            hours, minutes, seconds = raw.split(":", 2)
            value = max(value, int(hours) * 3600.0 + int(minutes) * 60.0 + float(seconds))
        except (TypeError, ValueError):
            continue
    if proc.returncode != 0 or value <= 0:
        detail = (proc.stderr or "").strip()[-800:]
        suffix = f"：{detail}" if detail else ""
        raise RuntimeError(f"无法读取音频时长：{path.name}{suffix}")
    return value


def _decoded_source(u: Any, src: pathlib.Path, out_dir: pathlib.Path) -> pathlib.Path:
    decoded = out_dir / "fast_restore_source.wav"
    if decoded.exists() and decoded.stat().st_mtime_ns >= src.stat().st_mtime_ns:
        return decoded
    proc = subprocess.run(
        [
            u.find_ffmpeg(), "-y", "-hide_banner", "-loglevel", "error", "-i", str(src),
            "-map_metadata", "-1", "-ac", "2", "-ar", "44100", "-acodec", "pcm_s16le", str(decoded),
        ], **compat.no_window_kwargs(),
        capture_output=True,
    )
    if proc.returncode != 0 or not decoded.exists():
        detail = (proc.stderr or b"").decode("utf-8", errors="ignore")[-800:]
        raise RuntimeError(f"智能上传预解码失败：{detail}")
    return decoded


def _find_rubberband(u: Any) -> Optional[str]:
    """只接受与包内 ffmpeg 同目录、随 App 一起交付的 Rubber Band。

    不再探测 Homebrew 或系统 PATH；否则开发机有 Rubber Band、客户机没有时，
    会让同一首音频采用不同处理引擎，产生难以复现的客户差异。
    """
    try:
        candidate = pathlib.Path(u.find_ffmpeg()).with_name(compat.exe_name("rubberband"))
    except Exception:
        return None
    if not candidate.is_file() or not os.access(candidate, os.X_OK):
        return None
    try:
        proc = subprocess.run([str(candidate), "--version"], **compat.no_window_kwargs(), capture_output=True, timeout=5)
        if proc.returncode == 0:
            return str(candidate)
    except Exception:
        pass
    return None


def _atempo_filter(speed: float) -> str:
    value = max(0.01, float(speed))
    parts = []
    while value > 2.0 + 1e-8:
        parts.append("atempo=2.0")
        value /= 2.0
    parts.append(f"atempo={value:.8f}")
    return ",".join(parts)


def preprocess_restore(
    u: Any,
    src: pathlib.Path,
    out_dir: pathlib.Path,
    speed: float,
    pitch_semitones: int = 0,
) -> tuple[pathlib.Path, float]:
    """把整首压缩到 speed 倍速；优先使用 Win 3.1 同类 Rubber Band 算法。"""
    decoded = _decoded_source(u, src, out_dir)
    safe = re.sub(r"[^a-zA-Z0-9_.-]+", "_", src.stem)[:48] or "song"
    out_path = out_dir / f"{safe}_preproc_spd{speed:.2f}x.wav"
    rubberband = _find_rubberband(u)
    if rubberband:
        cmd = [
            rubberband, "-q", "-2", "--centre-focus", "-c", "5",
            "--tempo", f"{speed:.8f}", "--pitch", str(int(pitch_semitones)),
            str(decoded), str(out_path),
        ]
        engine = "Rubber Band"
    else:
        if int(pitch_semitones) != 0:
            raise RuntimeError("当前电脑缺少 Rubber Band，无法在智能上传中改变音高")
        cmd = [
            u.find_ffmpeg(), "-y", "-hide_banner", "-loglevel", "error", "-i", str(decoded),
            "-filter:a", _atempo_filter(speed), "-acodec", "pcm_s16le", "-ar", "44100", str(out_path),
        ]
        engine = "FFmpeg atempo fallback"
    _log(u, f"[智能上传] {engine} 正在生成整曲 {speed:.0f}X 上传文件")
    proc = subprocess.run(cmd, **compat.no_window_kwargs(), capture_output=True)
    if proc.returncode != 0 or not out_path.exists():
        detail = (proc.stderr or b"").decode("utf-8", errors="ignore")[-1000:]
        raise RuntimeError(f"智能上传 {speed:.0f}X 预处理失败：{detail}")
    content_sec = _probe_duration(u, out_path)
    _log(u, f"[智能上传] {speed:.0f}X 文件完成：{content_sec:.2f} 秒")
    return out_path, content_sec


def detect_bpm(u: Any, src: pathlib.Path, out_dir: pathlib.Path) -> tuple[float, bool]:
    """用 onset 自相关估计 BPM；失败时回退 120。"""
    np = u.np
    if np is None:
        return 120.0, False
    mono = out_dir / "_fast_restore_bpm_22k.wav"
    try:
        proc = subprocess.run(
            [u.find_ffmpeg(), "-y", "-hide_banner", "-loglevel", "error", "-i", str(src),
             "-ac", "1", "-ar", "22050", "-acodec", "pcm_s16le", str(mono)], **compat.no_window_kwargs(),
            capture_output=True,
        )
        if proc.returncode != 0 or not mono.exists():
            raise RuntimeError("decode mono failed")
        arr, rate, _channels = u._read_wav_np(mono)
        x = arr.astype(np.float64).reshape(-1)
        if x.size < rate:
            raise RuntimeError("audio too short")
        hop = 512
        frames = 1 + (len(x) - 1) // hop
        energy = np.empty(frames, dtype=np.float64)
        for index in range(frames):
            frame = x[index * hop:(index + 1) * hop]
            energy[index] = float(np.sqrt(np.mean(frame * frame))) if frame.size else 0.0
        onset = np.diff(energy, prepend=energy[:1])
        onset[onset < 0] = 0.0
        if float(np.max(onset)) <= 0:
            raise RuntimeError("no onsets")
        onset -= onset.mean()
        fps = rate / hop
        min_lag = int(math.floor(fps * 60.0 / 200.0))
        max_lag = min(int(math.ceil(fps * 60.0 / 50.0)), len(onset) - 1)
        ac = np.correlate(onset, onset, mode="full")[len(onset) - 1:]
        window = ac[min_lag:max_lag + 1]
        if window.size == 0 or float(np.max(window)) <= 0:
            raise RuntimeError("autocorr empty")
        bpm = 60.0 * fps / (min_lag + int(np.argmax(window)))
        while bpm < 70.0:
            bpm *= 2.0
        while bpm > 180.0:
            bpm /= 2.0
        bpm = round(bpm, 1)
        _log(u, f"[智能上传] 检测 BPM：{bpm}")
        return bpm, True
    except Exception as exc:
        _log(u, f"[智能上传] BPM 检测未完成，使用 120：{exc}")
        return 120.0, False
    finally:
        try:
            mono.unlink(missing_ok=True)
        except Exception:
            pass


def build_dense_warp_markers(
    content_sec: float,
    timeline_sec: float,
    bps: float,
    subdivisions: int = 16,
) -> Dict[str, Any]:
    content = max(0.01, float(content_sec))
    timeline = max(content, float(timeline_sec))
    unit = (os.environ.get("SUNO_WARP_MARKER_UNIT", "beat") or "beat").strip().lower()
    subdivisions = max(1, int(subdivisions))
    end_beats = timeline * bps
    markers: Dict[str, Any] = {"0": 0}
    for step in range(1, int(math.floor(end_beats * subdivisions)) + 1):
        beat = step / subdivisions
        timeline_pos = beat / bps
        if timeline_pos >= timeline:
            break
        source_sec = content * (timeline_pos / timeline)
        if 0 < source_sec < content:
            value = round(beat, 6) if unit == "beat" else round(timeline_pos, 6)
            markers[str(round(source_sec, 6))] = value
    markers[str(round(content, 6))] = round(end_beats, 6) if unit == "beat" else round(timeline, 6)
    return markers


def validate_cloud_render(final_clip: Dict[str, Any], original_sec: float, tolerance_pct: float) -> Dict[str, Any]:
    metadata = final_clip.get("metadata") or {}
    try:
        rendered_sec = float(metadata.get("duration") or 0.0)
    except Exception:
        rendered_sec = 0.0
    tolerance = max(5.0, original_sec * float(tolerance_pct))
    duration_ok = rendered_sec > 0 and abs(rendered_sec - original_sec) <= tolerance
    audio_ok = bool(final_clip.get("audio_url"))
    remix_ok = bool(metadata.get("can_remix"))
    status_ok = str(final_clip.get("status") or "").lower() == "complete"
    return {
        "ok": status_ok and duration_ok and audio_ok and remix_ok,
        "mode": "cloud_metadata",
        "renderedSec": round(rendered_sec, 3),
        "originalSec": round(original_sec, 3),
        "durationToleranceSec": round(tolerance, 3),
        "durationOk": duration_ok,
        "cloudAudioAvailable": audio_ok,
        "canRemix": remix_ok,
        "statusOk": status_ok,
    }


def _single_track_state(
    u: Any,
    client: Any,
    project_id: str,
    out_dir: pathlib.Path,
    row: Dict[str, Any],
    bpm: float,
    subdivisions: int,
) -> tuple[Dict[str, Any], float]:
    project = client.api("GET", f"/api/studio/project/{project_id}")
    u.write_json(out_dir / "project_before_restore.json", project)
    state = copy.deepcopy(project.get("state")) if isinstance(project, dict) and isinstance(project.get("state"), dict) else u.load_template_state()
    bps = float(bpm) / 60.0
    timing = dict(state.get("timing") or {})
    timing.update({"type": "manual", "bps": bps, "lockBPS": True})
    timing.setdefault("firstBeatSeconds", 0.0)
    timing.setdefault("bpsAutomation", [])
    state["timing"] = timing
    base_track = next((track for track in state.get("tracks", []) if track.get("type") == "audio"), (state.get("tracks") or [None])[0])
    if not base_track:
        raise RuntimeError("Studio 工程没有可用音轨")
    track = copy.deepcopy(base_track)
    track["clips"] = []
    track["solo"] = False
    track["mute"] = False
    track["arm"] = False
    track.pop("takeLanes", None)
    track.pop("clipCreationIntents", None)
    timeline_sec = max(0.01, float(row["duration"]))
    content_sec = max(0.01, float(row.get("contentDurationSec") or timeline_sec))
    timeline_beats = timeline_sec * bps
    content_beats = content_sec * bps
    marker_hash = "warp_" + uuid.uuid4().hex
    markers = build_dense_warp_markers(content_sec, timeline_sec, bps, subdivisions)
    clip = {
        "type": "audio", "streaming": False, "name": row["fileName"], "color": "#02AF4A",
        "amplitude": 1, "transposition": 0, "readStartBeats": 0,
        "fadeInBeats": 0, "fadeOutBeats": 0, "fadeInCurve": 1, "fadeOutCurve": 1,
        "startBeats": 0, "endBeats": timeline_beats,
        "loop": {"startBeats": 0, "endBeats": content_beats, "enabled": False},
        "warp": {"enabled": True, "awaitingAnalysis": False, "markersHash": marker_hash},
        "id": str(uuid.uuid4()), "clipId": row["clipId"], "uploadId": None,
        "mute": False, "reversed": False, "awaitingContentAlignment": False,
    }
    track["clips"] = [clip]
    state["tracks"] = [track]
    state["markersRegistry"] = {marker_hash: markers}
    state["selection"] = {**(state.get("selection") or {}), "focusedArea": "timeline", "focusedTrackId": track.get("id")}
    if isinstance(state.get("loop"), dict):
        state["loop"].update({"startBeats": 0, "endBeats": max(8, timeline_beats), "enabled": False})
    _log(u, f"[智能恢复] {content_sec:.2f}秒 → {timeline_sec:.2f}秒，Warp点={len(markers)}")
    return state, timeline_beats


def assemble_and_render(
    u: Any,
    client: Any,
    project_id: str,
    out_dir: pathlib.Path,
    row: Dict[str, Any],
    title: str,
    bpm: float,
    subdivisions: int,
    render: bool,
) -> Dict[str, Any]:
    state, end_beats = _single_track_state(u, client, project_id, out_dir, row, bpm, subdivisions)
    bps = float(bpm) / 60.0
    payload = {"project_id": project_id, "state": state, "title": title or "Untitled Project"}
    u.write_json(out_dir / "save_project_restore_payload.json", payload)
    save = client.api("POST", "/api/studio/save-project", payload, timeout=120)
    u.write_json(out_dir / "save_project_restore_response.json", save)
    render_resp = None
    final_clip = None
    if render:
        version_id = save.get("version_id") if isinstance(save, dict) else None
        render_resp, final_clip = u.export_full_song_to_library(
            client=client,
            state=state,
            title=title,
            project_id=project_id,
            version_id=version_id,
            start_beats=0,
            end_beats=end_beats,
            bps=bps,
            out_dir=out_dir,
            file_prefix="render_state_restore",
            log_prefix="智能恢复",
        )
    return {
        "projectId": project_id,
        "versionId": save.get("version_id") if isinstance(save, dict) else None,
        "render": render_resp,
        "finalClip": final_clip,
        "clipCount": 1,
        "totalSeconds": float(row["duration"]),
    }


def _stage_path(out_dir: pathlib.Path) -> pathlib.Path:
    return out_dir / "fast_restore_manifest.json"


_FINGERPRINT_CACHE: Dict[tuple[str, int, int], str] = {}


def _source_fingerprint(src: pathlib.Path) -> str:
    """稳定识别同一音源，不依赖 GUI 临时文件路径或 mtime。"""
    stat = src.stat()
    key = (str(src), int(stat.st_size), int(stat.st_mtime_ns))
    cached = _FINGERPRINT_CACHE.get(key)
    if cached:
        return cached
    digest = hashlib.sha256()
    with src.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    value = digest.hexdigest()
    _FINGERPRINT_CACHE[key] = value
    return value


def _load_stage(u: Any, out_dir: pathlib.Path, src: pathlib.Path) -> Dict[str, Any]:
    data = u.read_json(_stage_path(out_dir), {}) or {}
    try:
        stat = src.stat()
    except Exception:
        return {}
    saved_fingerprint = str(data.get("sourceFingerprint") or "").strip().lower()
    if saved_fingerprint:
        if int(data.get("sourceSize") or -1) != int(stat.st_size):
            return {}
        if saved_fingerprint != _source_fingerprint(src):
            return {}
    elif (
        int(data.get("sourceSize") or -1) != int(stat.st_size)
        or int(data.get("sourceMtimeNs") or -1) != int(stat.st_mtime_ns)
    ):
        # 兼容 1.0.7 及更早的旧进度文件。
        return {}
    return data if isinstance(data, dict) else {}


def _save_stage(u: Any, out_dir: pathlib.Path, src: pathlib.Path, data: Dict[str, Any]) -> None:
    stat = src.stat()
    payload = dict(data)
    payload.update({
        "source": str(src), "sourceSize": int(stat.st_size), "sourceMtimeNs": int(stat.st_mtime_ns),
        "sourceFingerprint": _source_fingerprint(src),
        "mode": "fast_restore",
    })
    u.write_json(_stage_path(out_dir), payload)


def find_resume_run(u: Any, work_base: pathlib.Path, src: pathlib.Path) -> Optional[pathlib.Path]:
    if not work_base.exists():
        return None
    for run_dir in sorted((path for path in work_base.iterdir() if path.is_dir()), reverse=True):
        if (run_dir / "SUCCESS_SUMMARY.json").exists():
            continue
        data = _load_stage(u, run_dir, src)
        if data and data.get("stage") != "done":
            return run_dir
    return None


def _is_intercept_error(u: Any, exc: Exception) -> bool:
    if u.is_policy_block_error(exc) or u.is_lyrics_copyright_error(exc):
        return True
    text = str(exc).lower()
    return any(token in text for token in ["blocked", "rejected", "audible_magic", "existing recording", "copyright"])


def _whole_upload(u: Any, client: Any, audio: pathlib.Path, original_sec: float, content_sec: float, speed: float) -> Dict[str, Any]:
    segment = u.Segment(
        index=1, path=audio, fileName=audio.name,
        srcStartSec=0.0, srcEndSec=content_sec,
        timelineStartSec=0.0, timelineEndSec=original_sec,
        duration=original_sec, fadeInSec=0.0, fadeOutSec=0.0,
    )
    row = u.try_upload_once(client, segment, 1, attempts=1, submit_gate=None)
    if not row.get("clipId"):
        raise RuntimeError("整曲上传已完成，但 Suno 没有返回可用于 Studio 的 clipId")
    row["speedUploadFactor"] = float(speed)
    row["contentDurationSec"] = float(content_sec)
    return row


def run(u: Any, args: Any, client: Any, src: pathlib.Path, out_dir: pathlib.Path, title: str) -> Dict[str, Any]:
    current_started = time.time()
    original_sec = _probe_duration(u, src)
    if original_sec < 3.0:
        raise RuntimeError("智能上传不支持少于 3 秒的音频")
    _log(u, f"[智能上传] 已读取音频：原始 {original_sec:.2f} 秒")
    stage = _load_stage(u, out_dir, src)
    started = float(stage.get("startedEpoch") or current_started)
    if not stage.get("startedEpoch"):
        stage["startedEpoch"] = started
        _save_stage(u, out_dir, src, stage)
    bpm = float(stage.get("bpm") or 0.0)
    if bpm <= 0:
        bpm, _detected = detect_bpm(u, src, out_dir)
        stage.update({"stage": "bpm", "bpm": bpm})
        _save_stage(u, out_dir, src, stage)
    row = stage.get("row") if isinstance(stage.get("row"), dict) else None
    if os.environ.get("SUNO_FORCE_SLICE_FALLBACK", "0") == "1" and getattr(args, "slice_fallback", True) and not (row and row.get("clipId")):
        # 验收/回归测试通道：跳过整曲尝试，直接演练切分兜底全链路（正常用户不设置该环境变量）
        _log(u, "[智能上传] SUNO_FORCE_SLICE_FALLBACK=1：跳过整曲尝试，直接进入切分兜底")
        import slice_fallback_mac
        return slice_fallback_mac.run(
            u, args, client, src, out_dir, title, stage,
            save_stage=lambda: _save_stage(u, out_dir, src, stage),
            original_sec=original_sec, bpm=bpm, started=started,
        )
    # [2026-07-20 正式直切] 这是唯一入口：所有歌曲都跳过 2X/4X 整曲尝试，
    # 直接从阶梯第 1 档（4X + 10s）开始。旧版本遗留的整曲 row 不再复用，
    # 防止一次断点续传把正式策略悄悄切回旧通路。
    if row and row.get("clipId"):
        _log(u, "[智能上传] 检测到旧版整曲进度，已忽略并按正式直切策略重新开始")
        stage.pop("row", None)
        stage.pop("usedSpeed", None)
    _log(u, "[智能上传] 正式直切模式：直接进入第 1 档（4X + 10 秒切分）")
    stage["entryMode"] = "force-slice"
    _save_stage(u, out_dir, src, stage)
    import slice_fallback_mac
    return slice_fallback_mac.run(
        u, args, client, src, out_dir, title, stage,
        save_stage=lambda: _save_stage(u, out_dir, src, stage),
        original_sec=original_sec, bpm=bpm, started=started,
    )


def selftest(u: Any) -> int:
    """不连接 Suno：验证 2X/4X、BPM 与 Warp Marker 结构。"""
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="fengling_fast_restore_"))
    try:
        tone = tmp / "tone.wav"
        proc = subprocess.run(
            [u.find_ffmpeg(), "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
             "-i", "sine=frequency=220:duration=8", "-ac", "2", "-ar", "44100", str(tone)], **compat.no_window_kwargs(),
            capture_output=True,
        )
        if proc.returncode != 0:
            raise RuntimeError("无法生成自检音频")
        original = _probe_duration(u, tone)
        _pre2, duration2 = preprocess_restore(u, tone, tmp, 2.0, 0)
        _pre4, duration4 = preprocess_restore(u, tone, tmp, 4.0, 0)
        if abs(duration2 - original / 2.0) >= 0.6 or abs(duration4 - original / 4.0) >= 0.6:
            raise RuntimeError(f"变速时长不正确：orig={original} 2X={duration2} 4X={duration4}")
        bpm, _detected = detect_bpm(u, tone, tmp)
        markers = build_dense_warp_markers(duration2, original, 2.0, 16)
        keys = sorted(float(key) for key in markers)
        if keys[0] != 0.0 or len(markers) < 10 or any(keys[index] >= keys[index + 1] for index in range(len(keys) - 1)):
            raise RuntimeError("Warp Marker 结构不正确")
        cloud = validate_cloud_render(
            {"status": "complete", "audio_url": "https://example.invalid/audio.mp3", "metadata": {"duration": original, "can_remix": True}},
            original, 0.06,
        )
        if not cloud.get("ok"):
            raise RuntimeError("云端校验逻辑未通过")
        print(json.dumps({
            "ok": True, "rubberband": _find_rubberband(u), "originalSec": original,
            "speed2Sec": duration2, "speed4Sec": duration4, "bpm": bpm,
            "warpMarkerCount": len(markers),
        }, ensure_ascii=False, indent=2), flush=True)
        return 0
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)
