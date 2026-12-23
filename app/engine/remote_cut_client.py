#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

import base64
import gzip
import json
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

import numpy as np


ENVELOPE_STEP_MS = 10
ENVELOPE_RMS_MS = 50


class RemoteCutError(RuntimeError):
    pass


def _mono_float32(pcm: bytes, channels: int, sample_width: int) -> np.ndarray:
    if sample_width != 2:
        raise RemoteCutError(f"只支持 16-bit PCM，当前 sample_width={sample_width}")
    arr = np.frombuffer(pcm, dtype="<i2")
    if channels > 1:
        frames = len(arr) // channels
        arr = arr[: frames * channels].reshape(-1, channels).mean(axis=1)
    return arr.astype(np.float32, copy=False)


def extract_envelope(
    pcm: bytes,
    channels: int,
    sample_width: int,
    rate: int,
    step_ms: int = ENVELOPE_STEP_MS,
    rms_ms: int = ENVELOPE_RMS_MS,
) -> Tuple[np.ndarray, np.ndarray, Dict[str, Any]]:
    mono = _mono_float32(pcm, channels, sample_width)
    n = int(len(mono))
    if n <= 0:
        raise RemoteCutError("空音频，无法提取包络")

    step = max(1, int(step_ms / 1000.0 * rate))
    win = max(1, int(rms_ms / 1000.0 * rate))
    half = win // 2

    sq = mono.astype(np.float64) ** 2
    cumsq = np.concatenate(([0.0], np.cumsum(sq)))
    centers = np.arange(0, n, step, dtype=np.int64)
    starts = np.clip(centers - half, 0, n)
    ends = np.clip(centers + half, 0, n)
    lengths = np.maximum(1, ends - starts).astype(np.float64)

    rms_env = np.sqrt((cumsq[ends] - cumsq[starts]) / lengths).astype(np.float32)
    abs_env = np.abs(mono[centers]).astype(np.float32)
    meta = {
        "step_ms": int(step_ms),
        "rms_ms": int(rms_ms),
        "rate": int(rate),
        "channels": int(channels),
        "sample_width": int(sample_width),
        "duration_sec": float(n / rate),
        "num_samples": int(len(centers)),
        "envelope_dtype": "f4",
    }
    return rms_env, abs_env, meta


def _encode_env(arr: np.ndarray) -> str:
    if arr.dtype != np.float32:
        arr = arr.astype(np.float32)
    return base64.b64encode(gzip.compress(arr.tobytes(), compresslevel=6)).decode("ascii")


def _validate_cuts(cuts: List[float], duration_sec: float, max_sec: float) -> None:
    if len(cuts) < 2:
        raise RemoteCutError(f"远端返回切点过少: {cuts}")
    if abs(cuts[0]) > 0.001:
        raise RemoteCutError(f"第一个切点必须是 0.0，实际为 {cuts[0]}")
    if abs(cuts[-1] - duration_sec) > 0.08:
        raise RemoteCutError(f"最后一个切点必须接近总时长 {duration_sec:.3f}s，实际为 {cuts[-1]:.3f}s")
    for i in range(1, len(cuts)):
        if cuts[i] <= cuts[i - 1]:
            raise RemoteCutError(f"切点必须递增: {cuts[i - 1]} >= {cuts[i]}")
        if cuts[i] - cuts[i - 1] > max_sec + 0.15:
            raise RemoteCutError(f"第 {i} 段过长: {cuts[i] - cuts[i - 1]:.3f}s > {max_sec:.3f}s")


def remote_split_plan(
    pcm: bytes,
    channels: int,
    sample_width: int,
    rate: int,
    target_sec: float,
    max_sec: float,
    search_sec: float,
    overlap_sec: float,
    remote_url: str,
    api_key: str = "",
    timeout: int = 20,
    retries: int = 1,
) -> Tuple[List[float], Dict[str, Any]]:
    remote_url = (remote_url or "").strip()
    if not remote_url:
        raise RemoteCutError("未配置远端算法接口 URL")

    rms_env, abs_env, meta = extract_envelope(pcm, channels, sample_width, rate)
    body = {
        "rms_b64": _encode_env(rms_env),
        "abs_b64": _encode_env(abs_env),
        "meta": meta,
        "params": {
            "target_sec": float(target_sec),
            "max_sec": float(max_sec),
            "search_sec": float(search_sec),
            "overlap_sec": float(overlap_sec),
        },
        "client": {
            "name": "jinyin-studio",
            "protocol": "remote-cut-v1",
        },
    }
    payload = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "JinyinStudio/remote-cut-v1",
    }
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
        headers["X-Jinyin-Api-Key"] = api_key

    last_error: Optional[Exception] = None
    for attempt in range(max(1, retries + 1)):
        req = urllib.request.Request(remote_url, data=payload, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                data = json.loads(raw) if raw else {}
                if data.get("ok") is False:
                    raise RemoteCutError(str(data.get("message") or "远端算法返回 ok=false"))
                cuts = [float(x) for x in (data.get("cuts") or [])]
                _validate_cuts(cuts, meta["duration_sec"], float(max_sec))
                return cuts, data
        except RemoteCutError:
            raise
        except urllib.error.HTTPError as exc:
            text = exc.read().decode("utf-8", errors="replace")
            last_error = RemoteCutError(f"HTTP {exc.code}: {text[:500]}")
        except Exception as exc:
            last_error = exc
        if attempt < retries:
            time.sleep(0.6 * (attempt + 1))
    raise RemoteCutError(f"远端切点请求失败: {last_error}")


def local_even_cuts(duration_sec: float, target_sec: float) -> List[float]:
    target_sec = max(1.0, float(target_sec))
    cuts = [0.0]
    t = target_sec
    while t < duration_sec - 0.05:
        cuts.append(round(t, 3))
        t += target_sec
    if cuts[-1] < duration_sec:
        cuts.append(round(duration_sec, 3))
    return cuts


__all__ = ["RemoteCutError", "extract_envelope", "remote_split_plan", "local_even_cuts"]
