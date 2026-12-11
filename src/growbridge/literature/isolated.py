"""Text extraction that never stalls the daemon's event loop (ruling R8).

The daemon that fetches sources also drives the greenhouse devices. A PDF is parsed in a child
process (``text_worker``) with a wall-clock limit and, on Linux, an address-space limit; a child
that runs too long, dies or answers nonsense makes the PDF ``pdf_unreadable``. The child gets
only ``PATH``, the locale and a ``PYTHONPATH`` naming the parent's own ``growbridge``, so it runs
the same code and sees no secret of the parent. HTML and plain text are linear to parse and
bounded by the source size limit; they are read in a worker thread.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

import growbridge
from growbridge.literature.text import ContentError, ExtractedText, extract_text

log = logging.getLogger(__name__)

PDF = "application/pdf"
TIMEOUT_SECONDS = 60.0
MEMORY_BYTES = 1_000_000_000
WORKER = "growbridge.literature.text_worker"
KEPT_ENVIRONMENT = ("PATH", "LANG", "LC_ALL")
CHILD_REASONS = frozenset({"pdf_unreadable", "no_readable_text"})


def package_root() -> Path:
    """The directory holding the imported ``growbridge`` package (a worktree's ``src``)."""
    return Path(growbridge.__file__).resolve().parents[1]


def child_environment() -> dict[str, str]:
    kept = {name: os.environ[name] for name in KEPT_ENVIRONMENT if name in os.environ}
    return {**kept, "PYTHONPATH": str(package_root())}


def worker_command(max_chars: int) -> list[str]:
    return [sys.executable, "-s", "-m", WORKER, str(max_chars)]


def _memory_cap(memory_bytes: int) -> Callable[[], None] | None:
    """Sets RLIMIT_AS in the child; None where the limit is not enforced (macOS)."""
    if not sys.platform.startswith("linux"):
        return None
    import resource

    def cap() -> None:
        resource.setrlimit(resource.RLIMIT_AS, (memory_bytes, memory_bytes))

    return cap


async def _child_output(
    command: Sequence[str], data: bytes, timeout_seconds: float, memory_bytes: int
) -> bytes:
    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=child_environment(),
            cwd=str(package_root()),
            preexec_fn=_memory_cap(memory_bytes),
        )
    except OSError as error:
        log.error("cannot start the PDF text worker: %s", error)
        raise ContentError("pdf_unreadable") from error
    try:
        async with asyncio.timeout(timeout_seconds):
            out, _ = await process.communicate(data)
    except TimeoutError:
        log.warning("PDF text extraction took over %s s; the worker was killed", timeout_seconds)
        raise ContentError("pdf_unreadable") from None
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode != 0:
        log.warning("the PDF text worker exited with %s", process.returncode)
        raise ContentError("pdf_unreadable")
    return out


def _answer(out: bytes, max_chars: int) -> ExtractedText:
    try:
        answer = json.loads(out)
    except ValueError:
        raise ContentError("pdf_unreadable") from None
    if not isinstance(answer, dict):
        raise ContentError("pdf_unreadable")
    if "error" in answer:
        reason = answer["error"]
        raise ContentError(reason if reason in CHILD_REASONS else "pdf_unreadable")
    text, truncated = answer.get("text"), answer.get("truncated")
    if not isinstance(text, str) or not text or not isinstance(truncated, bool):
        raise ContentError("pdf_unreadable")
    return ExtractedText(text=text[:max_chars], truncated=truncated or len(text) > max_chars)


async def extract_isolated(
    data: bytes,
    content_type: str,
    max_chars: int,
    charset: str | None = None,
    *,
    timeout_seconds: float = TIMEOUT_SECONDS,
    memory_bytes: int = MEMORY_BYTES,
    command: Sequence[str] | None = None,
) -> ExtractedText:
    """``extract_text`` off the event loop; ``command`` replaces the worker (tests only)."""
    if content_type != PDF:
        return await asyncio.to_thread(extract_text, data, content_type, max_chars, charset)
    argv = list(command) if command is not None else worker_command(max_chars)
    out = await _child_output(argv, data, timeout_seconds, memory_bytes)
    return _answer(out, max_chars)
