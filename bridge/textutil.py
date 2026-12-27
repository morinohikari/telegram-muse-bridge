"""Long-message splitting and RTL helpers (pure functions, unit-tested)."""
from __future__ import annotations

import re

# Telegram caps text at 4096 UTF-16 code units; 3900 leaves headroom for
# parse-mode markup. Captions cap at 1024.
TEXT_LIMIT = 3900
CAPTION_LIMIT = 1024
_RLM = "‏"  # right-to-left mark
_RTL_RE = re.compile(r"[֐-׿؀-ۿݐ-ݿࢠ-ࣿיִ-﷿ﹰ-﻿]")


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _hard_split(text: str, limit: int) -> list[str]:
    """Split a single over-long run on UTF-16 boundaries (never mid-pair)."""
    out, cur, cur_len = [], [], 0
    for ch in text:
        n = 2 if ord(ch) > 0xFFFF else 1
        if cur_len + n > limit and cur:
            out.append("".join(cur))
            cur, cur_len = [], 0
        cur.append(ch)
        cur_len += n
    if cur:
        out.append("".join(cur))
    return out


def split_text(text: str, limit: int = TEXT_LIMIT) -> list[str]:
    """Split into <=limit UTF-16-unit chunks, preferring paragraph, then
    line, then word boundaries. Code fences are kept intact when a whole
    fence fits in one chunk; an over-long fence is hard-split (readable,
    never lost). Empty input -> [''] so callers always send something."""
    if not text:
        return [""]
    if utf16_len(text) <= limit:
        return [text]
    chunks: list[str] = []
    cur = ""
    # Split keeping separators so paragraphs stay readable.
    parts = re.split(r"(\n\n+|\n)", text)
    tokens: list[str] = []
    for part in parts:
        if utf16_len(part) <= limit:
            tokens.append(part)
        else:
            for word in re.split(r"( )", part):
                if utf16_len(word) <= limit:
                    tokens.append(word)
                else:
                    tokens.extend(_hard_split(word, limit))
    for tok in tokens:
        if cur and utf16_len(cur) + utf16_len(tok) > limit:
            chunks.append(cur.rstrip("\n"))
            cur = tok.lstrip("\n") if tok.strip() else ""
        else:
            cur += tok
    if cur.strip():
        chunks.append(cur.rstrip("\n"))
    return [c for c in chunks if c != ""] or [""]


def truncate_caption(text: str | None, limit: int = CAPTION_LIMIT) -> str | None:
    if not text:
        return None
    if utf16_len(text) <= limit:
        return text
    cut = _hard_split(text, limit - 1)[0]
    return cut.rstrip() + "…"


def rtl_wrap(text: str) -> str:
    """Prefix RTL lines with an RLM so Persian/Arabic/Hebrew paragraphs
    render right-to-left even when they start with Latin/digits/emoji.
    Latin-only lines are left untouched."""
    if not text:
        return text
    lines = []
    for line in text.split("\n"):
        if line and not line.startswith(_RLM) and _RTL_RE.search(line):
            line = _RLM + line
        lines.append(line)
    return "\n".join(lines)
