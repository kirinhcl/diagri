"""Readable text out of fetched HTML, plain text and PDF documents."""

from __future__ import annotations

from dataclasses import dataclass
from html.parser import HTMLParser
from io import BytesIO

import pypdf

ALLOWED_TYPES = frozenset({"text/html", "application/xhtml+xml", "text/plain", "application/pdf"})
MAX_PDF_PAGES = 500
# Not "form": ASP.NET pages wrap the whole body in one.
_SKIPPED = frozenset(
    {"script", "style", "noscript", "template", "nav", "header", "footer", "aside", "svg"}
)
_BLOCKS = frozenset(
    {"p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "br", "section", "article"}
)


class ContentError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class ExtractedText:
    text: str
    truncated: bool


class _Article(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in _SKIPPED:
            self._skip_depth += 1
        elif tag in _BLOCKS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIPPED:
            self._skip_depth = max(0, self._skip_depth - 1)
        elif tag in _BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self.parts.append(data)


def _decode(data: bytes, charset: str | None) -> str:
    try:
        return data.decode(charset or "utf-8", errors="replace")
    except LookupError:
        return data.decode("utf-8", errors="replace")


def _html_text(data: bytes, charset: str | None) -> str:
    parser = _Article()
    parser.feed(_decode(data, charset))
    parser.close()
    return "".join(parser.parts)


def _tidy(raw: str) -> str:
    """Each line stripped, and the whole: what the archived text keeps of ``raw``."""
    return "\n".join(line.strip() for line in raw.splitlines()).strip()


def _pdf_text(data: bytes, max_chars: int) -> tuple[str, bool]:
    """The text of the pages read, and whether pages were left unread (at the page cap, or
    once the text passed ``max_chars``). Whitespace the text drops is not counted."""
    try:
        reader = pypdf.PdfReader(BytesIO(data))
        pages = reader.pages
        chunks: list[str] = []
        total = 0
        for page in pages[:MAX_PDF_PAGES]:
            chunk = _tidy(page.extract_text() or "")
            total += len(chunk) + (1 if chunks else 0)
            chunks.append(chunk)
            if total > max_chars:
                break
        unread = len(chunks) < len(pages)
    except Exception as exc:
        raise ContentError("pdf_unreadable") from exc
    return "\n".join(chunks), unread


def extract_text(
    data: bytes, content_type: str, max_chars: int, charset: str | None = None
) -> ExtractedText:
    if content_type not in ALLOWED_TYPES:
        raise ContentError("content_type_not_allowed")
    unread = False
    if content_type == "application/pdf":
        raw, unread = _pdf_text(data, max_chars)
    elif content_type == "text/plain":
        raw = _decode(data, charset)
    else:
        raw = _html_text(data, charset)
    text = _tidy(raw)
    if not text:
        raise ContentError("no_readable_text")
    return ExtractedText(text=text[:max_chars], truncated=unread or len(text) > max_chars)
