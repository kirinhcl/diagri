"""Matching of quoted sentences, numbers, DOIs and titles against source text."""

from __future__ import annotations

import math
import re
import unicodedata

MIN_QUOTE_CHARS = 20
MAX_QUOTE_CHARS = 600
DOI_MAX = 200
# A DOI, bare or written as a doi.org address or with "doi:" in front.
DOI_PATTERN = (  # letters spelled out: a tool schema's pattern is ECMA-262, without inline flags
    r"^$|^(?:[Hh][Tt][Tt][Pp][Ss]?://(?:[Dd][Xx]\.)?[Dd][Oo][Ii]\.[Oo][Rr][Gg]/|[Dd][Oo][Ii]:)?"
    r"10\.[0-9]+/\S+$"
)
_DOI = re.compile(DOI_PATTERN)

_INVISIBLE = re.compile("[­​‌‍⁠﻿]")
_QUOTES = str.maketrans({c: "'" for c in "‘’‚‛"} | {c: '"' for c in "“”„‟"})
_DASHES = str.maketrans({c: "-" for c in "–—−‐"})
_HYPHEN_BREAK = re.compile(r"(?<=[a-z])-[ \t]*\n\s*(?=[a-z])")
_HYPHEN_KEPT = re.compile(r"(?<=[a-z])-[ \t]*\n\s*(?=[a-z])")
_SPACE = re.compile(r"\s+")
_NUMBER = re.compile(
    r"(?<![\w.,])(?P<sign>(?<![^\s(])-)?"
    r"(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+,\d{1,2}(?!\d)|\d+(?:\.\d+)?)"
)
_DOI_PREFIX = re.compile(r"^(?:https?://(?:dx\.)?doi\.org/|doi:)", re.IGNORECASE)


def normalize(text: str, *, join_hyphenation: bool = False) -> str:
    text = unicodedata.normalize("NFKC", text).casefold()
    text = _INVISIBLE.sub("", text)
    text = text.translate(_QUOTES).translate(_DASHES)
    if join_hyphenation:
        text = _HYPHEN_BREAK.sub("", text)
    else:
        text = _HYPHEN_KEPT.sub("-", text)
    return _SPACE.sub(" ", text).strip()


def quote_in_text(quote: str, text: str) -> bool:
    needle = normalize(quote)
    if not needle:
        return False
    return needle in normalize(text) or needle in normalize(text, join_hyphenation=True)


def _to_float(token: str) -> float:
    if re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?", token):
        return float(token.replace(",", ""))
    return float(token.replace(",", "."))


def numbers_in(text: str) -> tuple[float, ...]:
    text = text.translate(_DASHES)
    found = []
    for match in _NUMBER.finditer(text):
        value = _to_float(match.group("num"))
        found.append(-value if match.group("sign") else value)
    return tuple(found)


def value_in_quote(value: float, quote: str) -> bool:
    return any(
        math.isclose(value, found, rel_tol=1e-9, abs_tol=1e-9) for found in numbers_in(quote)
    )


def doi_key(doi: str) -> str:
    return _DOI_PREFIX.sub("", doi.strip()).strip().lower()


def plain_doi(doi: str) -> bool:
    """Whether ``doi`` is a DOI as a card proposal may give one: the pattern, whole, within
    ``DOI_MAX``. A paper record's DOI is the registrant's choice and is checked by nothing else."""
    return bool(doi) and len(doi) <= DOI_MAX and _DOI.fullmatch(doi) is not None


def title_in_citation(title: str, citation: str) -> bool:
    words = [w for w in re.findall(r"\w+", normalize(title)) if len(w) >= 3]
    if not words:
        return False
    cited = set(re.findall(r"\w+", normalize(citation)))
    return sum(w in cited for w in words) / len(words) >= 0.8
