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


CHARS_PER_TOKEN_MAX = 16  # prose averages 4-6; only text without word breaks reaches this


def _cost(text: str) -> int:
    """Packing size: tokens, but at least one per 16 characters, so text without word breaks (one 1 MB
    "word", a CJK run) still yields chunks of at most target*16 chars (audit sources-parsing#5)."""
    return max(count_tokens(text), -(-len(text) // CHARS_PER_TOKEN_MAX))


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
    tokens = _cost(segment)
    if tokens <= max_tokens:
        return [_Unit(start, end, tokens)]
    out: list[_Unit] = []
    words = [w for m in re.finditer(r"\S+", segment) for w in _hard_split(m, max_tokens)]
    i = 0
    while i < len(words):
        j, acc = i, 0
        while j < len(words) and (acc == 0 or acc + _cost(words[j].group()) <= max_tokens):
            acc += _cost(words[j].group())
            j += 1
        out.append(_Unit(start + words[i].start(), start + words[j - 1].end(), acc))
        i = j
    return out


class _Piece:
    """A slice of a word, with the same interface as re.Match for _split_long."""

    def __init__(self, text: str, start: int, end: int) -> None:
        self._text, self._start, self._end = text, start, end

    def group(self) -> str:
        return self._text[self._start : self._end]

    def start(self) -> int:
        return self._start

    def end(self) -> int:
        return self._end


def _hard_split(m: re.Match[str], max_tokens: int) -> list[_Piece]:
    """Text with no whitespace (CJK runs, long URLs, punctuation runs) is cut into bounded pieces, so no
    chunk is unbounded (audit sources-parsing#5)."""
    word, base = m.group(), m.start()
    if _cost(word) <= max_tokens:
        return [_Piece(m.string, base, m.end())]
    # Punctuation runs count one token per char; anything else is bounded by characters.
    size = max(1, max_tokens) if count_tokens(word) > max_tokens else max_tokens * CHARS_PER_TOKEN_MAX
    return [_Piece(m.string, base + i, base + min(i + size, len(word))) for i in range(0, len(word), size)]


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
