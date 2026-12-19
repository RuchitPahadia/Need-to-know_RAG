"""Sentence/paragraph-aware chunking with token overlap (FR-3).

Chunks are exact slices of the parsed text (`text[char_start:char_end]`), so citations can point at
precise offsets. Token counts use a word-piece approximation (words + punctuation), which tracks
the bge WordPiece count within ~15% on English prose; it only steers chunk sizes.
"""

from __future__ import annotations

import bisect
import re
from dataclasses import dataclass

from core.types import Chunk, ParsedText

_TOKEN_RE = re.compile(r"\w+|[^\w\s]")
# A unit ends at a paragraph break, or after sentence punctuation followed by whitespace.
_UNIT_END_RE = re.compile(r"\n\s*\n|(?<=[.!?])\s+")


def count_tokens(text: str) -> int:
    return len(_TOKEN_RE.findall(text))


@dataclass(frozen=True)
class _Unit:
    start: int
    end: int
    tokens: int


def _units(text: str, max_tokens: int) -> list[_Unit]:
    units: list[_Unit] = []
    pos = 0
    for m in _UNIT_END_RE.finditer(text):
        units.extend(_split_long(text, pos, m.start(), max_tokens))
        pos = m.end()
    units.extend(_split_long(text, pos, len(text), max_tokens))
    return units


def _split_long(text: str, start: int, end: int, max_tokens: int) -> list[_Unit]:
    """A single sentence longer than the target is split on word boundaries."""
    segment = text[start:end]
    if not segment.strip():
        return []
    tokens = count_tokens(segment)
    if tokens <= max_tokens:
        return [_Unit(start, end, tokens)]
    out: list[_Unit] = []
    words = list(re.finditer(r"\S+", segment))
    i = 0
    while i < len(words):
        j, acc = i, 0
        while j < len(words) and (acc == 0 or acc + count_tokens(words[j].group()) <= max_tokens):
            acc += count_tokens(words[j].group())
            j += 1
        out.append(_Unit(start + words[i].start(), start + words[j - 1].end(), acc))
        i = j
    return out


def chunk_text(parsed: ParsedText, target_tokens: int = 350, overlap_tokens: int = 50) -> list[Chunk]:
    if overlap_tokens >= target_tokens:
        raise ValueError("overlap must be smaller than the target size")
    text = parsed.text
    units = _units(text, target_tokens)
    if not units:
        return []

    page_offsets = [offset for offset, _ in parsed.page_starts]
    page_numbers = [page for _, page in parsed.page_starts]

    def page_at(char: int) -> int | None:
        if not page_offsets:
            return None
        idx = bisect.bisect_right(page_offsets, char) - 1
        return page_numbers[max(idx, 0)]

    chunks: list[Chunk] = []
    i = 0
    while i < len(units):
        j, tokens = i, 0
        while j < len(units) and (j == i or tokens + units[j].tokens <= target_tokens):
            tokens += units[j].tokens
            j += 1
        start, end = units[i].start, units[j - 1].end
        chunks.append(
            Chunk(
                ordinal=len(chunks),
                text=text[start:end],
                char_start=start,
                char_end=end,
                token_count=count_tokens(text[start:end]),
                page=page_at(start),
            )
        )
        if j >= len(units):
            break
        # Step back over trailing units until ~overlap_tokens are repeated, but always make progress.
        back, k = 0, j
        while k - 1 > i and back + units[k - 1].tokens <= overlap_tokens:
            k -= 1
            back += units[k].tokens
        i = k
    return chunks
