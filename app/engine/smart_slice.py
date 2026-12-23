#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

import json
import os
import pathlib
from typing import Any, Dict

from dev_backend import split_wav, write_json


SUPPORTED_PERTURBATIONS = {"", "none", "off"}


class AudioSlicer:
    """金银 Studio 安全版切片器。

    只做切点规划和原样切片；不做淡入淡出、归一化、变速、变调、EQ 或随机扰动。
    """

    def slice_and_process(
        self,
        input_path: str,
        output_dir: str,
        segment_duration: float = 4.0,
        perturbation: str = "none",
        max_attempts: int = 1,
        energy_threshold: float = 0.12,
        split_mode: str = "even",
        max_sec: float = 4.0,
        search_window: float = 1.0,
        overlap_sec: float = 0.0,
        remote_cut_url: str = "",
        remote_cut_api_key: str = "",
        remote_fallback: bool = True,
        **removed_options: Any,
    ) -> Dict[str, Any]:
        perturbation_key = (perturbation or "none").strip().lower()
        if perturbation_key not in SUPPORTED_PERTURBATIONS:
            raise ValueError('当前版本已移除扰动处理；perturbation 只支持 "none"。')
        if max_attempts != 1:
            raise ValueError("当前版本不做变体重试；max_attempts 必须为 1。")
        if any(str(k).lower() in {"fade_duration", "normalize", "target_peak"} for k in removed_options):
            raise ValueError("当前版本已移除淡入淡出和归一化参数。")

        source = pathlib.Path(input_path).expanduser().resolve()
        if not source.exists():
            raise FileNotFoundError(f"输入文件不存在: {source}")

        out_dir = pathlib.Path(output_dir).expanduser().resolve()
        out_dir.mkdir(parents=True, exist_ok=True)

        segment_duration = max(1.0, float(segment_duration))
        max_sec = max(segment_duration, float(max_sec))
        search_window = max(0.0, float(search_window))
        overlap_sec = max(0.0, float(overlap_sec))
        split_mode = split_mode if split_mode in {"remote", "smart", "even"} else "remote"

        url = remote_cut_url or os.environ.get("JINYIN_REMOTE_CUT_URL", "")
        api_key = remote_cut_api_key or os.environ.get("JINYIN_REMOTE_CUT_API_KEY", "")
        segments, manifest = split_wav(
            source,
            out_dir,
            target_sec=segment_duration,
            max_sec=max_sec,
            split_mode=split_mode,
            search_sec=search_window,
            overlap_sec=overlap_sec,
            remote_cut_url=url,
            remote_cut_api_key=api_key,
            remote_fallback=remote_fallback,
        )

        exported_files = [str(seg.path) for seg in segments]
        result = {
            "ok": True,
            "input_path": str(source),
            "output_dir": str(out_dir),
            "exported_files": exported_files,
            "segment_count": len(exported_files),
            "segment_duration": segment_duration,
            "split_mode": split_mode,
            "max_sec": max_sec,
            "search_window": search_window,
            "overlap_sec": overlap_sec,
            "energy_threshold": float(energy_threshold),
            "processing": "none",
            "remote_cut_url": url,
            "remote_fallback": bool(remote_fallback),
            "manifest_path": str(out_dir / "split_manifest.json"),
            "manifest": manifest,
        }
        write_json(out_dir / "smart_slice_result.json", result)
        return result


if __name__ == "__main__":
    print(json.dumps({"ok": True, "message": "Import AudioSlicer from smart_slice.py"}, ensure_ascii=False))
