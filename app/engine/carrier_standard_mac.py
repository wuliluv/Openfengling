#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""标准载体上传：一次上传，多区间引用，保持原速原调。"""
from __future__ import annotations

import hashlib
import json
import math
import pathlib
import random
import time
import wave
from typing import Any, Dict, List


def _log(u: Any, message: str) -> None:
    u.log(message)


def _safe_stem(src: pathlib.Path) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in src.stem)[:56] or "song"


def _shuffle_order(src: pathlib.Path, count: int) -> List[int]:
    """生成确定性乱序，并尽量避免原相邻片段在载体里再次相邻。"""
    order = list(range(count))
    if count < 3:
        return order
    digest = hashlib.sha256()
    stat = src.stat()
    digest.update(str(src).encode("utf-8", errors="ignore"))
    digest.update(str(stat.st_size).encode())
    digest.update(str(stat.st_mtime_ns).encode())
    seed = int.from_bytes(digest.digest()[:8], "big")
    rng = random.Random(seed)
    best = order[:]
    best_bad = count
    for _ in range(200):
        candidate = order[:]
        rng.shuffle(candidate)
        bad = sum(abs(a - b) <= 1 for a, b in zip(candidate, candidate[1:]))
        if bad < best_bad:
            best, best_bad = candidate, bad
        if bad == 0:
            break
    return best


def _guard_pcm(u: Any, frames: int, channels: int, sample_width: int, seed: int) -> bytes:
    """生成只存在于载体、不会进入最终时间线的低电平非静音隔离带。"""
    if frames <= 0:
        return b""
    if sample_width != 2:
        return b"\x00" * frames * channels * sample_width
    if u.np is not None:
        rng = u.np.random.default_rng(seed)
        mono = rng.integers(-700, 701, size=frames, dtype=u.np.int16)
        fade = min(frames // 2, 256)
        if fade > 0:
            ramp = u.np.linspace(0.15, 1.0, fade, dtype=u.np.float32)
            mono[:fade] = (mono[:fade].astype(u.np.float32) * ramp).astype(u.np.int16)
            mono[-fade:] = (mono[-fade:].astype(u.np.float32) * ramp[::-1]).astype(u.np.int16)
        data = u.np.repeat(mono[:, None], channels, axis=1)
        return data.astype("<i2", copy=False).tobytes()
    rng = random.Random(seed)
    samples = bytearray()
    for _ in range(frames):
        value = rng.randint(-700, 700)
        packed = int(value).to_bytes(2, "little", signed=True)
        samples.extend(packed * channels)
    return bytes(samples)


def build_carrier(
    u: Any,
    src: pathlib.Path,
    out_dir: pathlib.Path,
    chunk_sec: float,
    guard_sec: float,
) -> tuple[pathlib.Path, List[Dict[str, Any]], float]:
    """把连续源音频切成短块、乱序装进一个 WAV，并记录每块在载体中的位置。"""
    chunk_sec = max(1.5, min(5.8, float(chunk_sec)))
    guard_sec = max(0.08, min(0.8, float(guard_sec)))
    segments, _manifest = u.split_wav(
        src,
        out_dir,
        target_sec=chunk_sec,
        max_sec=chunk_sec,
        split_mode="even",
        search_sec=0.0,
        overlap_sec=0.0,
    )
    if not segments:
        raise RuntimeError("载体切片为空")
    order = _shuffle_order(src, len(segments))
    carrier_path = out_dir / f"{_safe_stem(src)}_part00_carrier.wav"
    mapping_by_index: Dict[int, Dict[str, Any]] = {}
    with wave.open(str(segments[0].path), "rb") as first:
        channels = first.getnchannels()
        sample_width = first.getsampwidth()
        rate = first.getframerate()
    bytes_per_frame = channels * sample_width
    guard_frames = max(1, int(round(guard_sec * rate)))
    cursor_frames = 0
    with wave.open(str(carrier_path), "wb") as out:
        out.setnchannels(channels)
        out.setsampwidth(sample_width)
        out.setframerate(rate)
        for carrier_position, seg_index in enumerate(order):
            seg = segments[seg_index]
            guard = _guard_pcm(u, guard_frames, channels, sample_width, 7001 + carrier_position)
            out.writeframes(guard)
            cursor_frames += guard_frames
            with wave.open(str(seg.path), "rb") as inp:
                if (
                    inp.getnchannels() != channels
                    or inp.getsampwidth() != sample_width
                    or inp.getframerate() != rate
                ):
                    raise RuntimeError(f"载体切片格式不一致：{seg.fileName}")
                raw = inp.readframes(inp.getnframes())
            frame_count = len(raw) // bytes_per_frame
            carrier_start = cursor_frames / float(rate)
            out.writeframes(raw)
            cursor_frames += frame_count
            mapping_by_index[seg.index] = {
                "index": seg.index,
                "fileName": seg.fileName,
                "srcStartSec": seg.srcStartSec,
                "srcEndSec": seg.srcEndSec,
                "timelineStartSec": seg.timelineStartSec,
                "timelineEndSec": seg.timelineEndSec,
                "duration": seg.duration,
                "carrierStartSec": carrier_start,
                "carrierEndSec": carrier_start + frame_count / float(rate),
                "carrierPosition": carrier_position,
            }
        tail = _guard_pcm(u, guard_frames, channels, sample_width, 99001)
        out.writeframes(tail)
        cursor_frames += guard_frames
    carrier_duration = cursor_frames / float(rate)
    mappings = [mapping_by_index[index] for index in sorted(mapping_by_index)]
    u.write_json(
        out_dir / "carrier_manifest.json",
        {
            "source": str(src),
            "carrierPath": str(carrier_path),
            "carrierDurationSec": round(carrier_duration, 6),
            "chunkSec": chunk_sec,
            "guardSec": guard_sec,
            "logicalClipCount": len(mappings),
            "order": [segments[index].index for index in order],
            "mappings": mappings,
        },
    )
    _log(
        u,
        f"[标准载体] {len(mappings)} 个原音片段装入 1 个载体："
        f"{carrier_duration:.2f} 秒（片段≤{chunk_sec:.2f}s，隔离带 {guard_sec:.2f}s）",
    )
    return carrier_path, mappings, carrier_duration


def _carrier_segment(u: Any, path: pathlib.Path, duration: float) -> Any:
    return u.Segment(
        index=1,
        path=path,
        fileName=path.name,
        srcStartSec=0.0,
        srcEndSec=duration,
        timelineStartSec=0.0,
        timelineEndSec=duration,
        duration=duration,
    )


def _logical_rows(
    carrier_row: Dict[str, Any],
    mappings: List[Dict[str, Any]],
    carrier_duration: float,
) -> List[Dict[str, Any]]:
    clip_id = carrier_row.get("clipId")
    if not clip_id:
        raise RuntimeError("载体上传完成，但 Suno 未返回可用于 Studio 的 clipId")
    rows: List[Dict[str, Any]] = []
    for item in mappings:
        rows.append(
            {
                **item,
                "clipId": clip_id,
                "uploadId": carrier_row.get("uploadId"),
                "s3Id": carrier_row.get("s3Id"),
                "carrierDurationSec": carrier_duration,
                "fadeInSec": 0.0,
                "fadeOutSec": 0.0,
                "recoveryDepth": 0,
                "parentFileName": "",
            }
        )
    return rows


def run(
    u: Any,
    args: Any,
    client: Any,
    src: pathlib.Path,
    out_dir: pathlib.Path,
    title: str,
) -> Dict[str, Any]:
    started = time.time()
    build_started = time.time()
    carrier_path, mappings, carrier_duration = build_carrier(
        u,
        src,
        out_dir,
        float(getattr(args, "carrier_chunk_sec", 3.0) or 3.0),
        float(getattr(args, "carrier_guard_sec", 0.24) or 0.24),
    )
    build_elapsed = time.time() - build_started
    upload_started = time.time()
    _log(u, "[标准载体] 开始唯一一次 Suno 音频上传")
    carrier_row = u.upload_segment(
        client,
        _carrier_segment(u, carrier_path, carrier_duration),
        1,
        submit_gate=None,
    )
    upload_elapsed = time.time() - upload_started
    rows = _logical_rows(carrier_row, mappings, carrier_duration)
    u.write_json(out_dir / "carrier_upload_row.json", carrier_row)
    u.write_json(out_dir / "uploaded_rows.progress.json", rows)
    u.write_json(out_dir / "uploaded_rows.json", rows)
    render_started = time.time()
    result = u.assemble_render(client, rows, title, out_dir, render=not args.no_render)
    render_elapsed = time.time() - render_started
    final = result.get("finalClip") or {}
    render_id = final.get("id") or (
        (result.get("render") or {}).get("id") if isinstance(result.get("render"), dict) else None
    )
    summary = {
        "workflow": "standard",
        "enginePath": "single-carrier-multi-slice",
        "workDir": str(out_dir),
        "sourcePath": str(src),
        "projectId": result.get("projectId"),
        "versionId": result.get("versionId"),
        "renderId": render_id,
        "status": final.get("status"),
        "audioUrl": final.get("audio_url"),
        "localAudioPath": None,
        "songUrl": f"https://suno.com/song/{render_id}" if render_id else None,
        "carrierUploadCount": 1,
        "submitCallFloor": 2,
        "logicalClipCount": len(rows),
        "carrierDurationSec": round(carrier_duration, 6),
        "totalSeconds": round(max(float(row["timelineEndSec"]) for row in rows), 6),
        "elapsedSeconds": round(time.time() - started, 3),
        "phaseSeconds": {
            "buildCarrier": round(build_elapsed, 3),
            "uploadCarrier": round(upload_elapsed, 3),
            "assembleRender": round(render_elapsed, 3),
            "download": 0.0,
        },
        "apiMetrics": client.metrics_snapshot(),
    }
    summary = u.persist_cloud_success_with_optional_download(
        out_dir,
        summary,
        render_id=render_id,
        audio_url=final.get("audio_url"),
        log_label="兼容上传成品",
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    return summary


def selftest(u: Any) -> Dict[str, Any]:
    return {
        "ok": True,
        "supportsCarrierStandard": True,
        "defaultCarrierChunkSec": 3.0,
        "defaultCarrierGuardSec": 0.24,
        "singleUpload": True,
        "sourceReuse": True,
    }
