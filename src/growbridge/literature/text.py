"""Readable text out of fetched HTML, plain text and PDF documents."""

from __future__ import annotations

from dataclasses import dataclass
from html.parser import HTMLParser
from io import BytesIO

import pypdf

ALLOWED_TYPES = frozenset({"text/html", "application/xhtml+xml", "text/plain", "application/pdf"})
MAX_PDF_PAGES = 500
_SKIPPED = frozenset(
    {"script", "style", "noscript", "template", "nav", "header", "footer", "aside", "svg", "form"}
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


def _pdf_text(data: bytes, max_chars: int) -> str:
    try:
        reader = pypdf.PdfReader(BytesIO(data))
        chunks: list[str] = []
        total = 0
        for page in reader.pages[:MAX_PDF_PAGES]:
            chunk = page.extract_text() or ""
            chunks.append(chunk)
            total += len(chunk)
            if total >= max_chars:
                break
    except Exception as exc:
        raise ContentError("pdf_unreadable") from exc
    return "\n".join(chunks)


def extract_text(
    data: bytes, content_type: str, max_chars: int, charset: str | None = None
) -> ExtractedText:
    if content_type not in ALLOWED_TYPES:
        raise ContentError("content_type_not_allowed")
    if content_type == "application/pdf":
        raw = _pdf_text(data, max_chars)
    elif content_type == "text/plain":
        raw = _decode(data, charset)
    else:
        raw = _html_text(data, charset)
    text = "\n".join(line.strip() for line in raw.splitlines()).strip()
    if not text:
        raise ContentError("no_readable_text")
    return ExtractedText(text=text[:max_chars], truncated=len(text) > max_chars)
