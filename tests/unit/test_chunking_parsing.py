from __future__ import annotations

import itertools
from pathlib import Path

import pytest

from core.chunking import chunk_text, count_tokens
from core.parsing import UnsupportedDocument, mime_for, parse
from core.types import ParsedText

SAMPLE = Path(__file__).resolve().parents[2] / "sample_data" / "docs"


def _doc(paragraphs: int = 40) -> str:
    return "\n\n".join(
        f"Paragraph {i} talks about topic {i}. " + " ".join(f"word{i}_{j}" for j in range(30))
        for i in range(paragraphs)
    )


def test_chunks_are_exact_slices_and_cover_the_text() -> None:
    text = _doc()
    chunks = chunk_text(ParsedText(text), target_tokens=120, overlap_tokens=20)
    assert len(chunks) > 3
    for c in chunks:
        assert text[c.char_start : c.char_end] == c.text
    assert chunks[0].char_start == 0
    assert chunks[-1].char_end == len(text.rstrip())
    for a, b in itertools.pairwise(chunks):
        assert b.char_start <= a.char_end, "consecutive chunks must touch or overlap"
        assert b.char_start > a.char_start, "chunking must make progress"


def test_chunks_respect_target_size() -> None:
    chunks = chunk_text(ParsedText(_doc()), target_tokens=120, overlap_tokens=20)
    assert max(c.token_count for c in chunks) <= 120
    assert [c.ordinal for c in chunks] == list(range(len(chunks)))


def test_overlap_is_present() -> None:
    chunks = chunk_text(ParsedText(_doc()), target_tokens=120, overlap_tokens=30)
    overlaps = [a.char_end - b.char_start for a, b in itertools.pairwise(chunks)]
    assert all(o > 0 for o in overlaps)


def test_a_single_huge_sentence_is_split() -> None:
    text = " ".join(f"w{i}" for i in range(2000))
    chunks = chunk_text(ParsedText(text), target_tokens=100, overlap_tokens=10)
    assert len(chunks) >= 20
    assert max(c.token_count for c in chunks) <= 100


def test_empty_text_has_no_chunks() -> None:
    assert chunk_text(ParsedText("   \n\n  "), 100, 10) == []


def test_count_tokens() -> None:
    assert count_tokens("Hello, world!") == 4


def test_markdown_and_pdf_parse_with_pages() -> None:
    md = parse((SAMPLE / "handbook.md").read_bytes(), mime_for("handbook.md"))
    assert "22 days" in md.text
    assert md.page_starts == ()
    pdf = parse((SAMPLE / "finance" / "q3-results.pdf").read_bytes(), "application/pdf")
    assert "18.4 million" in pdf.text
    assert [p for _, p in pdf.page_starts] == [1, 2]
    chunks = chunk_text(pdf, target_tokens=12, overlap_tokens=2)
    assert {c.page for c in chunks} == {1, 2}
    page_of = {c.page for c in chunks if "Net income" in c.text}
    assert page_of == {2}


def test_unsupported_types_are_rejected() -> None:
    with pytest.raises(UnsupportedDocument):
        mime_for("payload.exe")
    with pytest.raises(UnsupportedDocument):
        parse(b"\xff\xfe\x00garbage", "text/plain")
