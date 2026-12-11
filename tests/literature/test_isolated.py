"""Text extraction off the event loop: PDFs in a child process, other text in a thread."""

import json
import sys
import time

import pytest

from growbridge.literature.isolated import extract_isolated, package_root
from growbridge.literature.text import ContentError
from literature.pdf_support import tiny_pdf


async def test_a_pdf_is_read_in_a_child_process():
    out = await extract_isolated(tiny_pdf(["Optimum temperature 24 C"]), "application/pdf", 10_000)
    assert "Optimum temperature 24 C" in out.text and out.truncated is False


async def test_a_broken_pdf_is_unreadable():
    with pytest.raises(ContentError) as info:
        await extract_isolated(b"%PDF-1.4 garbage", "application/pdf", 100)
    assert info.value.reason == "pdf_unreadable"


async def test_a_child_that_runs_too_long_is_killed_and_the_pdf_is_unreadable():
    sleeper = [sys.executable, "-c", "import time; time.sleep(30)"]
    started = time.monotonic()
    with pytest.raises(ContentError) as info:
        await extract_isolated(
            b"%PDF", "application/pdf", 100, timeout_seconds=0.5, command=sleeper
        )
    assert info.value.reason == "pdf_unreadable"
    assert time.monotonic() - started < 10


@pytest.mark.parametrize(
    "code", ["import sys; sys.exit(3)", "print('not json')", "print('[1, 2]')"]
)
async def test_a_child_that_fails_or_answers_nonsense_gives_an_unreadable_pdf(code):
    with pytest.raises(ContentError) as info:
        await extract_isolated(
            b"%PDF", "application/pdf", 100, command=[sys.executable, "-c", code]
        )
    assert info.value.reason == "pdf_unreadable"


async def test_the_child_gets_no_secret_from_the_parent_environment(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-not-a-real-key")
    show_env = (
        "import json, os, sys; sys.stdin.buffer.read(); "
        "print(json.dumps({'text': json.dumps(dict(os.environ)), 'truncated': False}))"
    )
    out = await extract_isolated(
        b"%PDF", "application/pdf", 100_000, command=[sys.executable, "-c", show_env]
    )
    seen = json.loads(out.text)
    assert "ANTHROPIC_API_KEY" not in seen
    assert seen["PYTHONPATH"] == str(package_root())  # the child imports the parent's own code
    # macOS adds __CF_USER_TEXT_ENCODING and LC_CTYPE to every process it starts
    added_by_macos = {"LC_CTYPE", "__CF_USER_TEXT_ENCODING"}
    assert set(seen) <= {"PATH", "LANG", "LC_ALL", "PYTHONPATH"} | added_by_macos


async def test_html_and_plain_text_are_read_without_a_child_process():
    never = ["/nonexistent/never-run"]
    html = await extract_isolated(b"<p>Leaves</p>", "text/html", 100, "utf-8", command=never)
    plain = await extract_isolated(b"Roots", "text/plain", 100, command=never)
    assert html.text == "Leaves" and plain.text == "Roots"


async def test_a_page_with_only_scripts_has_no_readable_text():
    with pytest.raises(ContentError) as info:
        await extract_isolated(b"<script>x()</script>", "text/html", 100, "utf-8")
    assert info.value.reason == "no_readable_text"
