"""The notice of a service that cannot start: when it is sent, how often, and what it leaves behind.

Failed starts follow each other on a fake clock, with fake channels. The data folder names no write
host, so the pump-off that comes first in ``start_pump_off`` sends nothing here; the order of the
two is tested in ``test_serve_start_fails.py``."""

import asyncio
import errno
import fcntl
import json
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from full_disk_support import FULL, IOERR, sqlite_error

from growbridge import start_notice, start_pump_off
from growbridge.config import Settings
from growbridge.observer.channels import EmailChannel

DISK_FULL = sqlite_error(FULL, "database or disk is full")
CHATS = ("-100777001", "-100777002")
KEY = "k" * 32
TEXT = (
    "[critical] DiAGRI cannot start (disk full). Protection, watering and the workbench are not "
    "running. Check the pump and the tents on site, then ask an administrator to check the "
    "server's disk."
)


class Fake:
    """A channel with one recipient; ``answers`` are its next outcomes, then it accepts. An
    exception among them is raised."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.sent: list[str] = []

    async def send(self, text: str):
        self.sent.append(text)
        answer = self.answers.pop(0) if self.answers else "accepted"
        if isinstance(answer, BaseException):
            raise answer
        return answer


class Chats:
    """A channel with several recipients; those in ``refuse`` do not accept."""

    def __init__(self, chat_ids=CHATS, refuse=()):
        self.chat_ids, self.refuse = tuple(chat_ids), set(refuse)
        self.sent: list[str] = []

    async def send(self, text: str):
        return await self.send_missing(text, set())

    async def send_missing(self, _text: str, reached: set[int]):
        for place, chat in enumerate(self.chat_ids):
            if place not in reached:
                self.sent.append(chat)
                if chat not in self.refuse:
                    reached.add(place)
        return "accepted" if len(reached) == len(self.chat_ids) else "unknown"


class Rig:
    def __init__(self, folder: Path, monkeypatch):
        self.data, self.memory = folder / "data", folder / "memory"
        self.data.mkdir()
        self.memory.mkdir()
        self.roots = [self.memory]
        self.now = 1000.0
        self.phone = Fake()
        self.channels = {"telegram": self.phone}
        self.settings = Settings(
            device="SIMULATED",
            token=KEY,
            data_dir=self.data,
            auto_research=True,
        )

        def no_radio(_settings):
            raise AssertionError("no link to a device in these tests")

        monkeypatch.setattr(start_pump_off, "make_transport", no_radio)
        monkeypatch.setattr(start_pump_off, "_roots", lambda: self.roots)
        monkeypatch.setattr(start_notice, "default_channels", lambda: self.channels)
        monkeypatch.setattr(start_notice, "_now", lambda: self.now)

    def fail(self, error: BaseException = DISK_FULL) -> None:
        start_pump_off.after_failed_start(self.settings, error)

    def restarts(self, times: int, channel=None, every: float = 10.0) -> list[float]:
        """That many failed starts; the seconds since the first at which ``channel`` was sent to."""
        channel, began, at = channel or self.phone, self.now, []
        for _ in range(times):
            before = len(channel.sent)
            self.fail()
            at += [self.now - began] * (len(channel.sent) - before)
            self.now += every
        return at

    def marker(self) -> Path:
        [folder] = self.memory.glob("growbridge-told-*")
        return folder / "start.json"


@pytest.fixture
def rig(tmp_path, monkeypatch):
    return Rig(tmp_path, monkeypatch)


# --- once, not at every restart -------------------------------------------------------------------


def test_sixty_failed_starts_send_one_message_per_channel(rig):
    mail = Fake()
    rig.channels = {"telegram": rig.phone, "email": mail}
    assert rig.restarts(60) == [60.0]
    assert rig.phone.sent == mail.sent == [TEXT]


def test_a_short_fault_tells_nobody(rig):
    assert rig.restarts(6) == []


def test_a_refused_notice_is_tried_again_at_the_delays_of_the_outbox(rig):
    rig.phone.answers = ["failed"] * 4
    assert rig.restarts(120) == [60.0, 90.0, 150.0, 270.0, 510.0]


def test_the_delay_stays_at_its_longest(rig):
    rig.phone.answers = ["failed"] * 1000
    at = rig.restarts(100, every=300.0)
    assert {later - earlier for earlier, later in zip(at[8:], at[9:], strict=False)} == {1800.0}


def test_an_unknown_outcome_is_repeated_seldom_after_many_attempts(rig):
    rig.phone.answers = ["unknown"] * 1000
    at = rig.restarts(200, every=300.0)
    assert at[20] - at[19] == 6 * 3600


def test_one_channel_does_not_hold_up_or_repeat_the_other(rig):
    broken = Fake(*[OSError("no network")] * 100)
    rig.channels = {"email": broken, "telegram": rig.phone}
    assert rig.restarts(60) == [60.0]
    assert len(broken.sent) == 5


def test_a_start_killed_while_it_sends_does_not_send_at_every_restart(rig):
    rig.phone.answers = [KeyboardInterrupt() for _ in range(100)]
    for _ in range(60):
        try:
            rig.fail()
        except KeyboardInterrupt:
            pass
        rig.now += 10
    assert len(rig.phone.sent) == 5  # 60, 90, 150, 270 and 510 s after the first


def test_only_the_chats_that_have_not_accepted_get_it_again(rig):
    chats = Chats(refuse=CHATS[1:])
    rig.channels = {"telegram": chats}
    rig.restarts(8)
    chats.refuse = set()
    rig.restarts(60)
    assert chats.sent == [*CHATS, CHATS[1]]


def test_a_changed_chat_list_starts_afresh(rig):
    """Who accepted is noted by the place in the list, which then means somebody else."""
    rig.channels = {"telegram": Chats(refuse=CHATS[1:])}
    rig.restarts(8)
    changed = Chats(chat_ids=CHATS[::-1])
    rig.channels = {"telegram": changed}
    rig.restarts(60)
    assert changed.sent == [*CHATS[::-1]]


def test_after_seven_days_it_is_given_up(rig, monkeypatch):
    monkeypatch.setattr(start_notice, "NEW_FAULT_SECONDS", 7200.0)  # so that fewer starts do
    rig.phone.answers = ["failed"] * 1000
    at = rig.restarts(8 * 24, every=3600.0)
    assert at[-1] == 7 * 86400 - 3600


def test_a_failure_eleven_minutes_later_is_a_new_fault(rig):
    assert rig.restarts(10) == [60.0]
    rig.now += 660
    assert rig.restarts(10) == [60.0]


def test_one_failed_start_after_a_good_one_tells_nobody(rig):
    rig.fail()
    rig.now += 150
    start_pump_off.forget(rig.settings)  # what a good start calls
    rig.now += 150
    assert rig.restarts(10) == [60.0]


def test_a_fault_that_comes_back_after_a_good_start_is_told_again(rig):
    assert rig.restarts(10) == [60.0]
    start_pump_off.forget(rig.settings)
    rig.now += 60
    assert rig.restarts(60) == [60.0]


def test_a_marker_from_before_the_computer_restarted_does_not_count(rig):
    rig.restarts(10)
    rig.now = 50.0  # the clock counts from the start of the computer
    assert rig.restarts(10) == [60.0]


def test_the_message_names_the_cause_of_this_start(rig):
    rig.restarts(6)
    rig.fail(sqlite_error(IOERR))
    assert "cannot start (disk error)" in rig.phone.sent[0]


# --- the marker -----------------------------------------------------------------------------------


def test_the_attempt_is_in_the_marker_before_it_is_sent(rig):
    noted = []

    class Looks(Fake):
        async def send(self, text):
            noted.append(json.loads(rig.marker().read_text())["channels"]["telegram"]["attempts"])
            return await super().send(text)

    rig.phone = Looks()
    rig.channels = {"telegram": rig.phone}
    rig.restarts(10)
    assert noted == [1]


def test_without_a_place_for_the_marker_nobody_is_told(rig, caplog):
    rig.roots = []
    assert rig.restarts(60) == []
    assert "no notice is sent" in caplog.text


def test_a_marker_that_cannot_be_written_any_more_stops_the_notice(rig, monkeypatch, caplog):
    rig.restarts(6)

    def full(*_args, **_kwargs):
        raise OSError(errno.ENOSPC, "simulated")

    monkeypatch.setattr(Path, "write_text", full)
    assert rig.restarts(60) == []
    assert "no notice is sent" in caplog.text


def test_the_next_place_is_used_when_the_first_takes_nothing(rig, tmp_path):
    rig.roots = [tmp_path / "gone", rig.memory]
    assert rig.restarts(60) == [60.0]


@pytest.mark.parametrize("content", ["", "{", "[]", '{"first": 1}', '{"first": "x", "last": 2}'])
def test_a_marker_that_makes_no_sense_counts_as_none(rig, content):
    rig.restarts(10)
    rig.marker().write_text(content)
    assert rig.restarts(60) == [60.0]


@pytest.mark.parametrize(
    "broken",
    [
        "5",
        '{"telegram": 5}',
        '{"telegram": {}}',
        '{"telegram": {"recipients": "x", "attempts": Infinity, "next_at": 0,'
        ' "outcome": "failed", "reached": []}}',
        '{"telegram": {"recipients": "x", "attempts": 1, "next_at": 0,'
        ' "outcome": "failed", "reached": 7}}',
    ],
)
def test_a_marker_with_a_broken_channel_counts_as_none(rig, broken):
    rig.restarts(10)
    times = f'"first": {rig.now - 90}, "last": {rig.now - 10}'
    rig.marker().write_text(f'{{{times}, "channels": {broken}}}')
    assert rig.restarts(60) == [60.0]


def test_two_data_folders_and_two_devices_have_markers_of_their_own(rig, tmp_path):
    second = tmp_path / "second"
    second.mkdir()
    usual = rig.settings
    others = [{"data_dir": second}, {"device": "SIMULATED-2"}]
    assert rig.restarts(10) == [60.0]
    for change in others:
        rig.settings = usual.model_copy(update=change)
        assert rig.restarts(10) == [60.0]
    assert len(list(rig.memory.glob("growbridge-told-*"))) == 3
    start_pump_off.forget(rig.settings)
    assert len(list(rig.memory.glob("growbridge-told-*"))) == 2


def test_a_good_start_removes_the_marker_wherever_it_lies(rig, tmp_path):
    second = tmp_path / "second"
    second.mkdir()
    rig.restarts(10)
    rig.roots = [second]
    rig.restarts(10)
    rig.roots = [rig.memory, second]
    [folder] = second.iterdir()
    (folder / "start.json.new").write_text("cut off")
    start_pump_off.forget(rig.settings)
    assert not list(rig.memory.iterdir()) and not list(second.iterdir())


@pytest.mark.parametrize("how", ["link", "open to others", "a file", "locked", "another user"])
def test_forgetting_leaves_a_folder_that_is_not_ours_or_cannot_be_read(
    rig, tmp_path, monkeypatch, how
):
    rig.restarts(10)
    folder, moved = rig.marker().parent, tmp_path / "moved"
    marker = folder / "start.json"
    text = marker.read_text()
    if how == "link":
        folder.rename(moved)
        folder.symlink_to(moved)
    elif how == "open to others":
        folder.chmod(0o755)
    elif how == "a file":
        folder.rename(moved)
        folder.write_text("x")
        marker = moved / "start.json"
    elif how == "locked":
        folder.chmod(0o000)
    else:
        monkeypatch.setattr(start_notice.os, "getuid", lambda: 1)
    start_pump_off.forget(rig.settings)
    monkeypatch.undo()
    if how == "locked":
        folder.chmod(0o700)
    assert marker.read_text() == text


def test_the_notice_forgets_nothing_of_the_pump_offs(rig):
    [folder] = start_pump_off._folders(rig.settings)
    folder.mkdir(mode=0o700)
    (folder / start_pump_off.MARK).write_text("x")
    rig.restarts(10)
    start_notice.forget(rig.settings)
    assert list(rig.memory.iterdir()) == [folder]
    assert (folder / start_pump_off.MARK).read_text() == "x"


@pytest.mark.parametrize("how", ["link", "open to others"])
def test_a_folder_that_others_could_have_made_is_not_used(rig, tmp_path, how):
    rig.restarts(6)
    folder = rig.marker().parent
    if how == "link":
        folder.rename(tmp_path / "moved")
        folder.symlink_to(tmp_path / "moved")
    else:
        folder.chmod(0o755)
    assert rig.restarts(60) == []


def test_the_marker_and_the_log_hold_no_secret_and_no_recipient(rig, caplog):
    chats = Chats(refuse=CHATS[1:])
    mail = EmailChannel(["grower at example"], sender=lambda _message: None)
    broken = Fake(OSError(f"https://example.org/bot-{KEY}"))
    rig.channels = {"telegram": chats, "email": mail, "other": broken}
    caplog.set_level(0)
    rig.restarts(8)
    assert chats.sent and broken.sent
    written = rig.marker().read_text() + caplog.text
    for private in (*CHATS, KEY, "grower", "example.org", "Protection, watering"):
        assert private not in written


# --- nobody is told -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "error", [ValueError("a mistake"), OSError(errno.EADDRINUSE, "port"), sqlite_error(1)]
)
def test_another_error_tells_nobody(rig, error):
    for _ in range(60):
        rig.fail(error)
        rig.now += 10
    assert rig.phone.sent == [] and not list(rig.memory.iterdir())


def test_without_a_channel_only_the_log_says_so(rig, caplog):
    rig.channels = {}
    rig.restarts(60)
    assert "no notification channel is configured" in caplog.text
    assert not list(rig.memory.iterdir())


@pytest.mark.parametrize("held", [False, True])
def test_with_a_lock_file_that_only_opens_for_reading(rig, held):
    """Told while the lock is held; not at all when another service has it."""
    path = rig.data / "daemon.lock"
    path.touch()
    error = OSError(errno.EROFS, "Read-only file system", str(path))
    refused = []

    class Looks(Fake):
        async def send(self, text):
            with path.open("r") as other, pytest.raises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            refused.append(True)
            return await super().send(text)

    rig.phone = Looks()
    rig.channels = {"telegram": rig.phone}
    with path.open("r") as other:
        if held:
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for _ in range(10):
            start_pump_off.without_lock_file(rig.settings, path, error)
            rig.now += 10
    assert len(rig.phone.sent) == len(refused) == (0 if held else 1)


# --- it never holds up the end of the process -----------------------------------------------------


@pytest.mark.parametrize("broken", ["default_channels", "_now", "_keep", "_send"])
def test_an_error_of_the_notice_never_comes_out(rig, monkeypatch, caplog, broken):
    rig.restarts(6)

    def fails(*_args):
        raise RuntimeError(f"a mistake with {KEY}")

    monkeypatch.setattr(start_notice, broken, fails)
    rig.fail()
    assert "RuntimeError" in caplog.text and KEY not in caplog.text


@pytest.mark.parametrize("how", ["waits", "thread"])
def test_a_channel_that_does_not_answer_ends_in_time(rig, monkeypatch, how):
    """Also one whose thread cannot be stopped, as a mail server that is silent."""
    monkeypatch.setattr(start_notice, "SEND_SECONDS", 0.3)
    release = threading.Event()

    class Waits(Fake):
        async def send(self, text):
            await asyncio.Event().wait()

    stuck = Waits() if how == "waits" else EmailChannel(["x"], sender=lambda _: release.wait(20))
    rig.channels = {"email": stuck, "telegram": rig.phone}
    rig.restarts(6)
    began = time.monotonic()
    try:
        rig.fail()
        assert time.monotonic() - began < 3
    finally:
        release.set()
    assert rig.phone.sent == [TEXT]
    noted = json.loads(rig.marker().read_text())["channels"]
    assert (noted["email"]["outcome"], noted["telegram"]["outcome"]) == ("unknown", "accepted")


CHILD = """
import signal, sys, threading, time
from pathlib import Path
from growbridge import start_notice, start_pump_off
from growbridge.config import Settings
from growbridge.observer.channels import EmailChannel
sys.path.insert(0, sys.argv[2])
from full_disk_support import FULL, sqlite_error
folder = Path(sys.argv[1])
def sender(_message):
    print("sending", flush=True)
    if len(sys.argv) > 3:
        time.sleep(1)  # until the main thread waits in its event loop
        signal.pthread_kill(threading.get_ident(), int(sys.argv[3]))
    time.sleep(60)
start_pump_off._roots = lambda: [folder]
start_notice.SEND_SECONDS = 60
start_notice.default_channels = lambda: {"email": EmailChannel(["x"], sender=sender)}
settings = Settings(device="SIMULATED", token="x" * 32, data_dir=folder, auto_research=True)
for now in (0.0, 61.0):
    start_notice._now = lambda: now
    start_pump_off.after_failed_start(settings, sqlite_error(FULL))
"""


@pytest.mark.parametrize("wakes", [True, False])
@pytest.mark.parametrize("stop", [signal.SIGTERM, signal.SIGINT])
def test_a_stop_signal_ends_it_at_once(tmp_path, stop, wakes):
    """Also when the signal does not interrupt the main thread's wait: it came just before the
    wait began, or, as the child forces here, another thread received it."""
    itself = [] if wakes else [str(int(stop))]
    child = subprocess.Popen(
        [sys.executable, "-c", CHILD, str(tmp_path), str(Path(__file__).parent), *itself],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout.readline() == "sending\n"
        if wakes:
            child.send_signal(stop)
        began = time.monotonic()
        child.communicate(timeout=20)
        assert time.monotonic() - began < 5
        assert child.returncode == -stop
    finally:
        child.kill()
        child.wait()
