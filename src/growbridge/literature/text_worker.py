"""Reads a PDF's text in a process of its own (``python -m growbridge.literature.text_worker N``).

The PDF bytes come on stdin and ``N`` (the most characters to keep) as the only argument. The
answer is one JSON object on stdout: ``{"text": ..., "truncated": ...}``, or ``{"error": reason}``
for a document ``extract_text`` refuses. ``isolated.extract_isolated`` runs it, so a hostile PDF
can stall or exhaust only this process.
"""

from __future__ import annotations

import json
import sys

from growbridge.literature.text import ContentError, extract_text

PDF = "application/pdf"


def answer(data: bytes, max_chars: int) -> dict:
    try:
        extracted = extract_text(data, PDF, max_chars)
    except ContentError as error:
        return {"error": error.reason}
    return {"text": extracted.text, "truncated": extracted.truncated}


def main(argv: list[str]) -> int:
    max_chars = int(argv[1])
    sys.stdout.write(json.dumps(answer(sys.stdin.buffer.read(), max_chars)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
