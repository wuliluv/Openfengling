#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

import pathlib
import re
import sys
from typing import List


VENDOR = pathlib.Path(__file__).resolve().parent / "vendor"
if VENDOR.exists() and str(VENDOR) not in sys.path:
    sys.path.insert(0, str(VENDOR))

from pypinyin import Style, lazy_pinyin  # type: ignore


_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_TAG_RE = re.compile(r"^\s*\[[^\]]+\]\s*$")


def _is_cjk(ch: str) -> bool:
    return bool(_CJK_RE.match(ch))


def mandarin_to_pinyin(text: str) -> str:
    lines: List[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            lines.append("")
            continue
        if _TAG_RE.match(line):
            lines.append(line)
            continue

        out: List[str] = []
        latin_buf: List[str] = []

        def flush_latin() -> None:
            if latin_buf:
                out.append("".join(latin_buf))
                latin_buf.clear()

        for ch in line:
            if _is_cjk(ch):
                flush_latin()
                out.extend(lazy_pinyin(ch, style=Style.TONE, errors="default", strict=False))
            elif ch.isascii() and (ch.isalnum() or ch in "'-_"):
                latin_buf.append(ch)
            elif ch.isspace():
                flush_latin()
            else:
                flush_latin()
                if ch.strip():
                    out.append(ch)
        flush_latin()
        lines.append(" ".join(part for part in out if part))
    return "\n".join(lines).strip()


def convert_lyrics(text: str, mode: str = "mandarin_pinyin") -> str:
    mode = (mode or "mandarin_pinyin").strip()
    if mode in {"mandarin_pinyin", "pinyin", "国语转拼音"}:
        return mandarin_to_pinyin(text)
    if mode in {"cantonese_pinyin", "粤语转拼音"}:
        raise ValueError("粤语转拼音需要单独接粤语拼音库或远端模型，当前本地版先支持国语转拼音。")
    if mode in {"prompt_generate", "生成提示词"}:
        raise ValueError("生成提示词需要接你自己的远端模型接口，当前本地版先支持国语转拼音。")
    raise ValueError(f"不支持的歌词转换模式: {mode}")


__all__ = ["convert_lyrics", "mandarin_to_pinyin"]
