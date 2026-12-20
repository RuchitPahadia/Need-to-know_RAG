"""Parse source bytes into text. Supported: text/plain, text/markdown, application/pdf (FR-2)."""

from __future__ import annotations

import io
from pathlib import PurePosixPath

from core.types import ParsedText

SUPPORTED_MIME = {
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".pdf": "application/pdf",
}


MAX_PDF_PAGES = 2_000


class UnsupportedDocument(Exception):
    """The document type is not supported, or the file could not be parsed. Message never includes content."""


class DocumentTooLarge(UnsupportedDocument):
    """The document exceeds a configured size or page limit."""


def mime_for(path: str) -> str:
    suffix = PurePosixPath(path).suffix.lower()
    try:
        return SUPPORTED_MIME[suffix]
    except KeyError:
        raise UnsupportedDocument(f"unsupported file type {suffix or '(none)'}") from None


def parse(data: bytes, mime_type: str) -> ParsedText:
    if mime_type in ("text/plain", "text/markdown"):
        try:
            text = data.decode("utf-8-sig")  # -sig: a UTF-8 BOM is not part of the text
        except UnicodeDecodeError as exc:
            raise UnsupportedDocument("text file is not valid UTF-8") from exc
        return ParsedText(text=_normalise_ws(text))
    if mime_type == "application/pdf":
        return _parse_pdf(data)
    raise UnsupportedDocument(f"unsupported mime type {mime_type}")


def _parse_pdf(data: bytes) -> ParsedText:
    from pypdf import PdfReader

    try:
        reader = PdfReader(io.BytesIO(data))
        if len(reader.pages) > MAX_PDF_PAGES:
            raise DocumentTooLarge(f"PDF has {len(reader.pages)} pages; the limit is {MAX_PDF_PAGES}")
        parts: list[str] = []
        page_starts: list[tuple[int, int]] = []
        offset = 0
        for number, page in enumerate(reader.pages, start=1):
            page_text = _normalise_ws(page.extract_text() or "")
            if not page_text:
                continue
            if parts:
                parts.append("\n\n")
                offset += 2
            page_starts.append((offset, number))
            parts.append(page_text)
            offset += len(page_text)
    except DocumentTooLarge:
        raise
    except Exception as exc:  # pypdf raises many types on hostile input; all mean "cannot parse"
        raise UnsupportedDocument(f"could not parse PDF ({type(exc).__name__})") from exc
    return ParsedText(text="".join(parts), page_starts=tuple(page_starts))


def _normalise_ws(text: str) -> str:
    # NUL is not storable in Postgres text and never meaningful in a document.
    text = text.replace("\x00", "")
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    return "\n".join(lines).strip()
