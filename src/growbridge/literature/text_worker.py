"""Reads a PDF's text in a process of its own (``python -m growbridge.literature.text_worker N M``).

The PDF bytes come on stdin; ``N`` is the most characters to keep and ``M`` the address space, in
bytes, the worker may use. The answer is one JSON object on stdout: ``{"text": ..., "truncated":
...}``, or ``{"error": reason}`` for a document ``extract_text`` refuses. ``isolated.
extract_isolated`` runs it, so a hostile PDF can stall or exhaust only this process. The worker
caps its own memory before it reads anything: a ``preexec_fn`` in the parent would make the
multi-threaded daemon fork itself whole, which is unsafe (ruling R14).
"""

from __future__ import annotations

import json
import sys

from growbridge.literature.text import ContentError, extract_text

PDF = "application/pdf"


def cap_memory(memory_bytes: int) -> None:
    """Caps this process's address space on Linux, keeping a lower hard limit already in place.

    Elsewhere RLIMIT_AS is not enforced (macOS), so no limit is set there."""
    if not sys.platform.startswith("linux"):
        return
    import resource

    _soft, hard = resource.getrlimit(resource.RLIMIT_AS)
    cap = memory_bytes if hard == resource.RLIM_INFINITY else min(memory_bytes, hard)
    resource.setrlimit(resource.RLIMIT_AS, (cap, cap))


def answer(data: bytes, max_chars: int) -> dict:
    try:
        extracted = extract_text(data, PDF, max_chars)
    except ContentError as error:
        return {"error": error.reason}
    return {"text": extracted.text, "truncated": extracted.truncated}


def main(argv: list[str]) -> int:
    max_chars, memory_bytes = int(argv[1]), int(argv[2])
    cap_memory(memory_bytes)
    sys.stdout.write(json.dumps(answer(sys.stdin.buffer.read(), max_chars)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
