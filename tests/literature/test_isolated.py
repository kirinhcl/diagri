"""Text extraction off the event loop: PDFs in a child process, other text in a thread."""

import io
import json
import resource
import subprocess
import sys
import time

import pytest

from growbridge.literature import isolated, text_worker
from growbridge.literature.isolated import WORKER, extract_isolated, package_root, worker_command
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


# --- the memory cap: set by the worker itself, never by a preexec hook in the daemon (R14a) -----


def test_the_worker_is_told_its_character_and_memory_limits_on_argv():
    command = worker_command(1000, 5_000_000)
    assert command == [sys.executable, "-s", "-m", WORKER, "1000", "5000000"]


async def test_the_child_is_started_without_a_preexec_hook(monkeypatch):
    # preexec_fn makes the multi-threaded daemon fork itself whole before the exec, which is unsafe
    started = []

    async def refuse(*args, **kwargs):
        started.append((args, kwargs))
        raise OSError("not started in this test")

    monkeypatch.setattr(isolated.asyncio, "create_subprocess_exec", refuse)
    with pytest.raises(ContentError):
        await extract_isolated(tiny_pdf(["x"]), "application/pdf", 100, memory_bytes=5_000_000)

    ((args, kwargs),) = started
    assert args[-2:] == ("100", "5000000") and "preexec_fn" not in kwargs
    assert kwargs["env"] == isolated.child_environment()


def record_limits(monkeypatch, hard):
    calls = []
    monkeypatch.setattr(resource, "getrlimit", lambda kind: (hard, hard))
    monkeypatch.setattr(resource, "setrlimit", lambda kind, limits: calls.append((kind, limits)))
    return calls


def test_on_linux_the_worker_caps_its_own_address_space(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    calls = record_limits(monkeypatch, resource.RLIM_INFINITY)
    text_worker.cap_memory(5_000_000)
    assert calls == [(resource.RLIMIT_AS, (5_000_000, 5_000_000))]


def test_a_lower_hard_limit_already_in_place_is_kept(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    calls = record_limits(monkeypatch, 1_000_000)
    text_worker.cap_memory(5_000_000)
    assert calls == [(resource.RLIMIT_AS, (1_000_000, 1_000_000))]


def test_where_the_limit_is_not_enforced_the_worker_sets_none(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    calls = record_limits(monkeypatch, resource.RLIM_INFINITY)
    text_worker.cap_memory(5_000_000)
    assert calls == []


def test_the_worker_caps_its_memory_before_it_reads_the_pdf(monkeypatch, capsys):
    order = []
    pdf = tiny_pdf(["Sow at 18 C"])

    class Stdin:
        @property
        def buffer(self):
            order.append("read")
            return io.BytesIO(pdf)

    monkeypatch.setattr(text_worker, "cap_memory", lambda limit: order.append(("cap", limit)))
    monkeypatch.setattr(sys, "stdin", Stdin())

    assert text_worker.main(["text_worker", "100", "5000000"]) == 0
    assert order == [("cap", 5_000_000), "read"]
    assert json.loads(capsys.readouterr().out) == {"text": "Sow at 18 C", "truncated": False}


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="RLIMIT_AS is enforced on Linux")
def test_on_linux_a_worker_process_runs_under_the_cap():
    probe = (
        "import resource; from growbridge.literature.text_worker import cap_memory; "
        "cap_memory(300_000_000); print(resource.getrlimit(resource.RLIMIT_AS)[0])"
    )
    out = subprocess.run(
        [sys.executable, "-s", "-c", probe],
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(package_root())},
        check=True,
        timeout=60,
    )
    assert out.stdout.strip() == "300000000"
