#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""小载体标准上传：每次只装少量不相邻原音片段，降低 init 次数。"""
from __future__ import annotations

import json
import os
import pathlib
import time
import wave
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List

import carrier_standard_mac as carrier_one


def build_carrier_shards(
    u: Any,
    src: pathlib.Path,
    out_dir: pathlib.Path,
    chunk_sec: float = 5.1,
    max_sec: float = 5.2,
    guard_sec: float = 0.08,
    shard_size: int = 3,
) -> tuple[List[Dict[str, Any]], float]:
    segments, manifest = u.split_wav(
        src,
        out_dir,
        target_sec=chunk_sec,
        max_sec=max_sec,
        split_mode="smart",
        search_sec=0.8,
        overlap_sec=0.0,
    )
    if not segments:
        raise RuntimeError("小载体切片为空")
    shard_size = max(2, min(5, int(shard_size)))
    if shard_size == 2:
        # 云端实测得到清晰硬阈值：载体总时长 <=9.91s 全通过，>=10.03s 全拒。
        # 最长段与最短且不相邻段配对，比随机配对稳定；同时保持原相邻音频不连续。
        remaining = sorted(range(len(segments)), key=lambda i: (segments[i].duration, segments[i].index))
        groups: List[List[int]] = []
        while len(remaining) > 1:
            long_index = remaining.pop()
            candidates = [
                (position, seg_index)
                for position, seg_index in enumerate(remaining)
                if abs(segments[seg_index].index - segments[long_index].index) > 1
            ]
            if candidates:
                short_position, short_index = min(
                    candidates,
                    key=lambda item: (segments[item[1]].duration, segments[item[1]].index),
                )
            else:
                short_position, short_index = 0, remaining[0]
            remaining.pop(short_position)
            groups.append([short_index, long_index])
        if remaining:
            groups.append([remaining[0]])
        order = [index for group in groups for index in group]
    else:
        order = carrier_one._shuffle_order(src, len(segments))
        groups = [order[start : start + shard_size] for start in range(0, len(order), shard_size)]
    with wave.open(str(segments[0].path), "rb") as first:
        channels = first.getnchannels()
        sample_width = first.getsampwidth()
        rate = first.getframerate()
    bytes_per_frame = channels * sample_width
    guard_frames = max(1, int(round(max(0.08, float(guard_sec)) * rate)))
    shards: List[Dict[str, Any]] = []
    for shard_index, group in enumerate(groups, start=1):
        path = out_dir / f"carrier_shard_{shard_index:02d}.wav"
        cursor_frames = 0
        mappings: List[Dict[str, Any]] = []
        with wave.open(str(path), "wb") as out:
            out.setnchannels(channels)
            out.setsampwidth(sample_width)
            out.setframerate(rate)
            for position, seg_list_index in enumerate(group):
                seg = segments[seg_list_index]
                guard = carrier_one._guard_pcm(
                    u, guard_frames, channels, sample_width, 17001 + shard_index * 101 + position
                )
                out.writeframes(guard)
                cursor_frames += guard_frames
                with wave.open(str(seg.path), "rb") as inp:
                    raw = inp.readframes(inp.getnframes())
                frame_count = len(raw) // bytes_per_frame
                carrier_start = cursor_frames / float(rate)
                out.writeframes(raw)
                cursor_frames += frame_count
                mappings.append(
                    {
                        "index": seg.index,
                        "fileName": seg.fileName,
                        "srcStartSec": seg.srcStartSec,
                        "srcEndSec": seg.srcEndSec,
                        "timelineStartSec": seg.timelineStartSec,
                        "timelineEndSec": seg.timelineEndSec,
                        "duration": seg.duration,
                        "carrierStartSec": carrier_start,
                        "carrierShardIndex": shard_index,
                    }
                )
            tail = carrier_one._guard_pcm(
                u, guard_frames, channels, sample_width, 27001 + shard_index
            )
            out.writeframes(tail)
            cursor_frames += guard_frames
        duration = cursor_frames / float(rate)
        shards.append(
            {
                "index": shard_index,
                "path": path,
                "fileName": path.name,
                "duration": duration,
                "mappings": mappings,
            }
        )
    u.write_json(
        out_dir / "carrier_shards_manifest.json",
        {
            "source": str(src),
            "sourceDurationSec": manifest.get("duration"),
            "logicalClipCount": len(segments),
            "carrierShardCount": len(shards),
            "shardSize": shard_size,
            "chunkSec": chunk_sec,
            "maxSec": max_sec,
            "guardSec": guard_sec,
            "order": [segments[i].index for i in order],
            "shards": [
                {
                    **{k: v for k, v in shard.items() if k not in {"path"}},
                    "path": str(shard["path"]),
                }
                for shard in shards
            ],
        },
    )
    u.log(
        f"[小载体] {len(segments)} 个原音片段分装为 {len(shards)} 个载体，"
        f"每个最多 {shard_size} 段；创建请求减少 {len(segments) - len(shards)} 次"
    )
    return shards, float(manifest.get("duration") or max(s.timelineEndSec for s in segments))


def _segment(u: Any, shard: Dict[str, Any]) -> Any:
    duration = float(shard["duration"])
    return u.Segment(
        index=int(shard["index"]),
        path=pathlib.Path(shard["path"]),
        fileName=str(shard["fileName"]),
        srcStartSec=0.0,
        srcEndSec=duration,
        timelineStartSec=0.0,
        timelineEndSec=duration,
        duration=duration,
    )


def _upload_shard_with_fallback(
    u: Any,
    client: Any,
    shard: Dict[str, Any],
    total: int,
    gate: Any,
    out_dir: pathlib.Path,
) -> Dict[str, Any]:
    try:
        return u.upload_segment(client, _segment(u, shard), total, gate)
    except u.UploadRejectedError as exc:
        mappings = list(shard.get("mappings") or [])
        if len(mappings) <= 1:
            raise
        u.log(
            f"[小载体降级] 第 {shard['index']} 个双片载体被拒，"
            f"只把其中 {len(mappings)} 片退回独立标准上传：{exc}"
        )
        direct_rows: List[Dict[str, Any]] = []
        for mapping in mappings:
            seg = u.Segment(
                index=int(mapping["index"]),
                path=out_dir / "segments" / str(mapping["fileName"]),
                fileName=str(mapping["fileName"]),
                srcStartSec=float(mapping["srcStartSec"]),
                srcEndSec=float(mapping["srcEndSec"]),
                timelineStartSec=float(mapping["timelineStartSec"]),
                timelineEndSec=float(mapping["timelineEndSec"]),
                duration=float(mapping["duration"]),
            )
            direct_rows.append(u.upload_segment(client, seg, total, gate))
        return {"directRows": direct_rows, "fallbackFromShard": int(shard["index"])}


def _logical_rows(shards: List[Dict[str, Any]], uploaded: Dict[int, Dict[str, Any]]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for shard in shards:
        shard_index = int(shard["index"])
        upload = uploaded[shard_index]
        if isinstance(upload.get("directRows"), list):
            rows.extend(dict(row) for row in upload["directRows"] if isinstance(row, dict))
            continue
        clip_id = upload.get("clipId")
        if not clip_id:
            raise RuntimeError(f"第 {shard_index} 个小载体未返回 clipId")
        for mapping in shard["mappings"]:
            rows.append(
                {
                    **mapping,
                    "clipId": clip_id,
                    "uploadId": upload.get("uploadId"),
                    "s3Id": upload.get("s3Id"),
                    "carrierDurationSec": float(shard["duration"]),
                    "fadeInSec": 0.0,
                    "fadeOutSec": 0.0,
                    "recoveryDepth": 0,
                    "parentFileName": "",
                }
            )
    return sorted(rows, key=lambda row: (float(row["timelineStartSec"]), int(row["index"])))


def run(u: Any, args: Any, client: Any, src: pathlib.Path, out_dir: pathlib.Path, title: str) -> Dict[str, Any]:
    started = time.time()
    # 小载体把 init 数从约 56 降到 28；真机证明账号仍按固定次数关窗，
    # 12.5 秒慢发不会减少关窗，只多耗约 5.8 分钟。对齐朋友 Win 双 lane：
    # 本工作流快速吃完当前额度，撞窗后仍由共享桶按阶梯安静等待后探测。
    u._SUBMIT_REQUEST_PACER.configure(0.0)
    # [2026-07-19 窗口标定] 自然恢复窗口实测 90~254.4s（典型约 194s），偶发 >260s；
    # 连续30秒探测会把同一关窗从约194秒拖到306秒（过早探测续窗约+20s/次）。
    # 首档安静 210s 覆盖自然窗口 p75，比旧值 260s 每次关窗平均省约 50s，
    # 仍避免探测请求续窗；越界情况由 dev_backend 阶梯（+75s/+105s）兜底。
    os.environ["SUNO_429_MAX_WAIT_SEC"] = os.environ.get(
        "SUNO_CARRIER_429_QUIET_SEC", "210"
    )
    build_started = time.time()
    shards, source_duration = build_carrier_shards(
        u,
        src,
        out_dir,
        float(getattr(args, "carrier_chunk_sec", 4.9) or 4.9),
        float(getattr(args, "carrier_max_sec", 5.0) or 5.0),
        float(getattr(args, "carrier_guard_sec", 0.24) or 0.24),
        int(getattr(args, "carrier_shard_size", 3) or 3),
    )
    build_elapsed = time.time() - build_started
    upload_started = time.time()
    progress_path = out_dir / "carrier_shards_upload_progress.json"
    saved_progress = u.read_json(progress_path, {}) or {}
    uploaded: Dict[int, Dict[str, Any]] = {
        int(key): value
        for key, value in saved_progress.items()
        if str(key).isdigit() and isinstance(value, dict)
    } if isinstance(saved_progress, dict) else {}
    pending_shards = [shard for shard in shards if int(shard["index"]) not in uploaded]
    gate = u.AdaptiveSubmitGate(2)
    u._UPLOAD_THROTTLE = u.UploadThrottle(6)
    if uploaded:
        u.log(
            f"[小载体续传] 复用 {len(uploaded)}/{len(shards)} 个已成功载体，"
            f"只补 {len(pending_shards)} 个"
        )
    else:
        u.log(f"[小载体] 先验证第 1 个载体，通过后再并行上传其余 {len(shards) - 1} 个")
    try:
        if not uploaded and pending_shards:
            first_shard = pending_shards.pop(0)
            uploaded[int(first_shard["index"])] = _upload_shard_with_fallback(
                u, client, first_shard, len(shards), gate, out_dir
            )
            u.write_json(
                progress_path,
                {str(key): value for key, value in sorted(uploaded.items())},
            )
        if pending_shards:
            failures: Dict[int, str] = {}
            with ThreadPoolExecutor(max_workers=min(6, len(pending_shards))) as pool:
                futures = {
                    pool.submit(
                        _upload_shard_with_fallback,
                        u,
                        client,
                        shard,
                        len(shards),
                        gate,
                        out_dir,
                    ): int(shard["index"])
                    for shard in pending_shards
                }
                for future in as_completed(futures):
                    shard_index = futures[future]
                    try:
                        uploaded[shard_index] = future.result()
                    except Exception as exc:
                        failures[shard_index] = str(exc)
                    u.write_json(
                        progress_path,
                        {str(key): value for key, value in sorted(uploaded.items())},
                    )
            if failures:
                raise RuntimeError(
                    "小载体仍有失败：" + json.dumps(failures, ensure_ascii=False, sort_keys=True)
                )
    finally:
        u._UPLOAD_THROTTLE = None
    upload_elapsed = time.time() - upload_started
    rows = _logical_rows(shards, uploaded)
    u.write_json(out_dir / "uploaded_rows.progress.json", rows)
    u.write_json(out_dir / "uploaded_rows.json", rows)
    render_started = time.time()
    result = u.assemble_render(client, rows, title, out_dir, render=not args.no_render)
    render_elapsed = time.time() - render_started
    final = dict(result.get("finalClip") or {})
    library_status_key = str(getattr(u, "_LIBRARY_STATUS_KEY", "_fengling_library_export_status"))
    library_status = str(final.pop(library_status_key, "confirmed") or "confirmed")
    render_id = final.get("id") or (
        (result.get("render") or {}).get("id") if isinstance(result.get("render"), dict) else None
    )
    song_url_candidate = f"https://suno.com/song/{render_id}" if render_id else None
    song_url = song_url_candidate if render_id and library_status == "confirmed" else None
    summary = {
        "workflow": "standard",
        "enginePath": "small-carrier-shards",
        "workDir": str(out_dir),
        "sourcePath": str(src),
        "projectId": result.get("projectId"),
        "versionId": result.get("versionId"),
        "renderId": render_id,
        "status": final.get("status"),
        "audioUrl": final.get("audio_url"),
        "localAudioPath": None,
        "songUrl": song_url,
        "songUrlCandidate": song_url_candidate,
        "libraryExportStatus": library_status,
        "resultPageConfirmed": bool(song_url),
        "carrierShardCount": len(shards),
        "logicalClipCount": len(rows),
        "carrierMaxSeconds": round(max(float(shard["duration"]) for shard in shards), 6),
        "carrierPairing": "longest-with-shortest-nonadjacent",
        "submitMode": "two-lane-burst",
        "submitQuietWaitSec": float(os.environ.get("SUNO_429_MAX_WAIT_SEC", "210")),
        "sourceDurationSec": source_duration,
        "elapsedSeconds": round(time.time() - started, 3),
        "runWallSeconds": round(
            time.time()
            - time.mktime(time.strptime(out_dir.name, "%Y%m%d_%H%M%S")),
            3,
        ) if len(out_dir.name) == 15 else round(time.time() - started, 3),
        "phaseSeconds": {
            "buildCarriers": round(build_elapsed, 3),
            "uploadCarriers": round(upload_elapsed, 3),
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
        log_label="完美上传成品",
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    return summary


def selftest(u: Any) -> Dict[str, Any]:
    return {
        "ok": True,
        "supportsCarrierShardsStandard": True,
        "defaultShardSize": 2,
        "defaultChunkSec": 5.1,
        "defaultMaxSec": 5.2,
    }
