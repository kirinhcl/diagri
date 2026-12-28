"""One notice per channel when ``serve`` cannot start because of its databases or their disk.

The service manager starts the service again every few seconds, and none of those starts gets as
far as an alert. ``start_pump_off`` calls this module at the end of such a start, after its own
work, still under ``daemon.lock``. The notifications' own database may be the broken one, so what
was sent is noted in a small file beside the pump-off's mark, in a folder kept in memory where
there is one.

Nobody is told before the starts have failed for ``WAIT_SECONDS``. An attempt is noted before it
is sent, so a start that is killed meanwhile does not make the next one send again at once; where
it cannot be noted nothing is sent, since every restart would send. What a channel did not accept
is tried again by a later failed start, at the outbox's delays. A good start ends the fault and
removes the file (``forget``). The file holds no recipient, no
secret and no text, and the log names errors by their type only: their text may hold an address.
"""

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import os
import signal
import socket
import threading
import time
from collections.abc import Iterator, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import NamedTuple

from . import start_pump_off
from .config import Settings
from .observer.channels import NotifyChannel, Outcome, PartialChannel
from .observer.outbox import DEFAULT_MAX_ATTEMPTS, GIVE_UP_SECONDS, UNKNOWN_REPEAT_SECONDS
from .runtime import OUTBOX_BASE_SECONDS, OUTBOX_CAP_SECONDS, default_channels
from .transport import folder_trusted

log = logging.getLogger(__name__)

WAIT_SECONDS = 60.0  # a short lock or one hiccup of the disk disturbs nobody
NEW_FAULT_SECONDS = 600.0  # without a failed start for this long, the next one is a new fault
SEND_SECONDS = 15.0  # for all channels together: the next start, and its pump-off, wait for it
FOLDER, MARKER = "growbridge-told", "start.json"
PART = f"{MARKER}.new"  # the marker while it is written
TEXT = (
    "[critical] DiAGRI cannot start ({why}). Protection, watering and the workbench are not "
    "running. Check the pump and the tents on site, then ask an administrator to check the "
    "server's disk."
)


class Tried(NamedTuple):
    """What came of telling one channel."""

    recipients: str  # tells whether the channel's list is still the same, not who is on it
    attempts: int = 0
    next_at: float = 0.0
    outcome: Outcome = "failed"
    reached: tuple[int, ...] = ()  # the places in that list of those who accepted


class Told(NamedTuple):
    """The marker. Times are on the monotonic clock, which all processes share and which starts
    again with the computer."""

    first: float  # the first failed start of this fault
    last: float  # the latest one
    channels: Mapping[str, Tried]


_now = time.monotonic


def after_failed_start(settings: Settings, error: BaseException) -> None:
    """Tell every channel whose turn it is, if ``error`` is one of the databases or their disk.
    The caller holds ``daemon.lock`` and is done with the pump. It may raise."""
    why = start_pump_off.unusable(error, settings.data_dir)
    if why is None:
        return
    start = f"the service cannot start ({why})"
    channels = default_channels()
    if not channels:
        log.warning("%s; nobody is told: no notification channel is configured", start)
        return
    now = _now()
    told = _known(settings, channels, now)
    due = _due(told, now)
    # noted before anything is sent; the outcome replaces this when it is known
    attempts = {name: _after(told.channels[name], "unknown", now) for name in due}
    told = told._replace(channels={**told.channels, **attempts})
    if not _keep(settings, told):
        log.error("%s; no notice is sent: there is no place to note that it was", start)
        return
    if not due:
        log.info("%s; no notice is due, %.0f s after the first failure", start, now - told.first)
        return
    asyncio.run(_send(settings, told, {name: channels[name] for name in due}, why))


def forget(settings: Settings) -> None:
    """A good start ended the fault: the next one waits and is told anew. What cannot be removed
    in one place keeps no other place from being cleared."""
    for folder in _folders(settings):
        try:
            if folder_trusted(folder, os.getuid()):
                for name in (MARKER, PART):
                    (folder / name).unlink(missing_ok=True)
                folder.rmdir()
        except OSError as error:
            log.warning("the note of an earlier notice was not removed: %s", type(error).__name__)


def _due(told: Told, now: float) -> list[str]:
    if not WAIT_SECONDS <= now - told.first < GIVE_UP_SECONDS:
        return []
    return [
        name
        for name, tried in told.channels.items()
        if tried.outcome != "accepted" and tried.next_at <= now
    ]


def _after(tried: Tried, outcome: Outcome, now: float) -> Tried:
    """One more attempt, which ended with ``outcome``; the delays are those of the outbox."""
    attempts = tried.attempts + 1
    if outcome == "unknown" and attempts >= DEFAULT_MAX_ATTEMPTS:
        delay = UNKNOWN_REPEAT_SECONDS
    else:
        delay = min(OUTBOX_CAP_SECONDS, OUTBOX_BASE_SECONDS * 2 ** min(attempts - 1, 30))
    return tried._replace(attempts=attempts, outcome=outcome, next_at=now + delay)


# --- sending --------------------------------------------------------------------------------------


class _DaemonThreads(ThreadPoolExecutor):
    """Runs each call in a thread that the end of the process does not wait for. Sending an email
    and looking up a host name block a thread, which no time limit and no signal can stop."""

    def submit(self, fn, /, *args, **kwargs) -> Future:
        future: Future = Future()

        def run() -> None:
            if not future.set_running_or_notify_cancel():
                return
            try:
                result = fn(*args, **kwargs)
            except BaseException as error:
                future.set_exception(error)
            else:
                future.set_result(result)

        threading.Thread(target=run, daemon=True).start()
        return future


@contextlib.contextmanager
def _signals_wake(loop: asyncio.AbstractEventLoop) -> Iterator[None]:
    """Every signal wakes the loop. Python handles Ctrl-C in the main thread, and not while that
    waits: one that came just before the wait, or to another thread, would be left until a channel
    answers or its time is up. Who handles the signal, and how, stays the same."""
    woken, wakes = socket.socketpair()
    with woken, wakes:
        woken.setblocking(False)
        wakes.setblocking(False)
        loop.add_reader(woken, woken.recv, 4096)
        before = signal.set_wakeup_fd(wakes.fileno())
        try:
            yield
        finally:
            signal.set_wakeup_fd(before)
            loop.remove_reader(woken)


async def _send(
    settings: Settings, told: Told, channels: Mapping[str, NotifyChannel], why: str
) -> None:
    loop = asyncio.get_running_loop()
    loop.set_default_executor(_DaemonThreads())
    with _signals_wake(loop):
        await _send_all(settings, told, channels, why)


async def _send_all(
    settings: Settings, told: Told, channels: Mapping[str, NotifyChannel], why: str
) -> None:
    """All channels at the same time, so that a silent one takes none of the others' time. Each
    outcome is noted at once: the process may be ended before the others answer."""
    text = TEXT.format(why=why)
    sends = [_send_one(name, channels[name], text, told.channels[name]) for name in channels]
    for finished in asyncio.as_completed(sends):
        name, tried = await finished
        told = told._replace(channels={**told.channels, name: tried})
        log.warning(
            "the notice that the service cannot start, on channel %s: %s (attempt %d)",
            name,
            tried.outcome,
            tried.attempts,
        )
        if not _keep(settings, told):
            log.warning("that outcome could not be noted; the notice may be sent once more")


async def _send_one(
    name: str, channel: NotifyChannel, text: str, noted: Tried
) -> tuple[str, Tried]:
    """``noted`` counts this attempt already."""
    reached = set(noted.reached)
    outcome: Outcome = "unknown"
    try:
        async with asyncio.timeout(SEND_SECONDS):
            if isinstance(channel, PartialChannel):
                outcome = await channel.send_missing(text, reached)
            else:
                outcome = await channel.send(text)
    except Exception as error:  # TimeoutError too: it may have been sent all the same
        log.warning("channel %s raised %s; outcome unknown", name, type(error).__name__)
    before = noted._replace(attempts=noted.attempts - 1, reached=tuple(sorted(reached)))
    return name, _after(before, outcome, _now())


# --- the marker -----------------------------------------------------------------------------------


def _folders(settings: Settings) -> list[Path]:
    return start_pump_off.memory_folders(settings, FOLDER)


def _known(settings: Settings, channels: Mapping[str, NotifyChannel], now: float) -> Told:
    """What the starts before this one noted about this fault and these channels, with this start
    as the latest. A channel whose recipients changed counts as a new one."""
    found = [told for folder in _folders(settings) if (told := _read(folder, now)) is not None]
    told = max(found, key=lambda one: one.last, default=Told(now, now, {}))
    current = {}
    for name, channel in channels.items():
        fresh = Tried(_recipients(settings, channel))
        tried = told.channels.get(name, fresh)
        current[name] = tried if tried.recipients == fresh.recipients else fresh
    return Told(told.first, now, current)


def _recipients(settings: Settings, channel: NotifyChannel) -> str:
    """Keyed with the service's own token, so nobody can find the ids behind it by trying."""
    listed = getattr(channel, "chat_ids", None) or getattr(channel, "recipients", ())
    key, message = settings.token.encode(), json.dumps(list(listed)).encode()
    return hmac.new(key, message, hashlib.sha256).hexdigest()[:16]


def _read(folder: Path, now: float) -> Told | None:
    """None without a marker that can be read and belongs to this fault."""
    if not folder_trusted(folder, os.getuid()):
        return None
    try:
        kept = json.loads((folder / MARKER).read_text())
        told = Told(
            float(kept["first"]),
            float(kept["last"]),
            {name: _tried(tried) for name, tried in kept["channels"].items()},
        )
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return None
    # later than now: from before the computer was started again
    this_fault = told.first <= told.last <= now <= told.last + NEW_FAULT_SECONDS
    return told if this_fault else None


def _tried(kept: dict) -> Tried:
    return Tried(
        recipients=str(kept["recipients"]),
        attempts=int(kept["attempts"]),
        next_at=float(kept["next_at"]),
        outcome=kept["outcome"],
        reached=tuple(int(place) for place in kept["reached"]),
    )


def _keep(settings: Settings, told: Told) -> bool:
    """Whether the marker is written, whole, in one of the places."""
    channels = {name: tried._asdict() for name, tried in told.channels.items()}
    text = json.dumps({"first": told.first, "last": told.last, "channels": channels})
    for folder in _folders(settings):
        try:
            folder.mkdir(mode=0o700, exist_ok=True)
            if not folder_trusted(folder, os.getuid()):
                continue
            part = folder / PART
            part.write_text(text)
            part.replace(folder / MARKER)
            return True
        except OSError:
            continue
    return False
