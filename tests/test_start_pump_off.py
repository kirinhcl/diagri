"""The pump-off of a service that cannot start: which errors count, what the control ledger says,
what the simulated device receives, and when a later failed start sends nothing more."""

import asyncio
import errno
import fcntl
import hashlib
import logging
import sqlite3
import time
from pathlib import Path

import pytest
from full_disk_support import FULL, IOERR, PAGE, sqlite_error

from growbridge import start_notice, start_pump_off
from growbridge.archive.clock import SystemClock
from growbridge.archive.db import Database
from growbridge.archive.models import ActionRecord, ActionState, Channel, RightKind
from growbridge.config import Settings
from growbridge.control.late_ledger import META_CLEAN_STOP, STARTUP
from growbridge.control.ledger import FLAG_INTERLOCK, Ledger
from growbridge.service import Bridge
from growbridge.sim.device import SimulatedTransport

HOST = "host-a"
DEVICE = "SIMULATED"
DISK_FULL = sqlite_error(FULL, "database or disk is full")


class Rig:
    """A data folder left by a run, the simulated device, and what failed starts do with them."""

    def __init__(self, folder: Path, monkeypatch):
        self.data = folder / "data"
        self.data.mkdir()
        self.memory = folder / "memory"  # stands in for the folders kept in memory
        self.memory.mkdir()
        self.sim = SimulatedTransport()
        self.sim.external_change("outlet", "O4", mOnOff=1)
        self.connections = 0
        self.settings = self.with_settings()
        monkeypatch.setattr(start_pump_off, "make_transport", self._connect)
        monkeypatch.setattr(start_pump_off, "_roots", lambda: [self.memory])
        monkeypatch.setattr(start_notice, "default_channels", dict)  # never a real message
        real = Bridge.__init__

        def quick(bridge, *args, **kwargs):
            real(bridge, *args, **kwargs)
            bridge.request_timeout, bridge.readback_interval = 0.1, 0.01

        monkeypatch.setattr(Bridge, "__init__", quick)
        (self.data / "host_id").write_text(HOST + "\n")
        self.ledger = Ledger(Database(self.data / "control.sqlite3"))
        self.ledger.register_host(DEVICE, HOST, 1.0)

    def with_settings(self, **changes) -> Settings:
        base = {"controls_enabled": True, "auto_research": True, **changes}
        return Settings(device=DEVICE, token="x" * 32, data_dir=self.data, **base)

    def _connect(self, _settings):
        self.connections += 1
        return self.sim

    def leave(self, clean: str = "1", interlock: bool = False, started: bool = True) -> None:
        if started:
            self.ledger.event(STARTUP, {}, 1.0)
        if clean:
            self.ledger.set_meta(META_CLEAN_STOP, clean)
        self.ledger.set_flag(FLAG_INTERLOCK, interlock)

    def action(self, state: ActionState, channel=Channel.PUMP, settled=None) -> None:
        record = ActionRecord(
            request_id="action-1",
            state=state,
            channel=channel,
            planned_level=1,
            right_number=1,
            right_kind=RightKind.MANUAL,
            trigger="t",
            created_at=1.0,
            settled_at=settled,
        )
        self.ledger.insert_action(record, "")

    def grant(self) -> None:
        self.ledger.db.execute(
            "INSERT INTO control_rights(kind, device_id, recovery_number, granted_at, channels,"
            " levels) VALUES ('manual', ?, 1, 1, '[]', '[]')",
            (DEVICE,),
        )

    def fail(self, error: Exception = DISK_FULL, settings=None) -> None:
        start_pump_off.after_failed_start(settings or self.settings, error)

    @property
    def writes(self) -> list[dict]:
        sent = [c for c in self.sim.commands if c["method"] == "setConfigField"]
        return [c["params"] for c in sent]


def assert_only_pump_off(rig, times: int = 1) -> None:
    """The device was written ``times`` times, each time "outlet 4, manual, off", nothing else."""
    assert len(rig.writes) == times
    for params in rig.writes:
        assert params["keyPath"] == ["outlet", "O4"] and set(params) == {"keyPath", "O4"}
        assert (params["O4"]["modeType"], params["O4"]["mOnOff"]) == (0, 0)


@pytest.fixture
def rig(tmp_path, monkeypatch):
    made = Rig(tmp_path, monkeypatch)
    yield made
    made.ledger.db.close()


# --- which errors ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "code",
    [
        sqlite3.SQLITE_BUSY,
        FULL,
        sqlite3.SQLITE_READONLY,
        IOERR,
        sqlite3.SQLITE_CANTOPEN,
        sqlite3.SQLITE_CORRUPT,
        sqlite3.SQLITE_NOTADB,
    ],
)
def test_a_database_that_cannot_be_used_counts_also_behind_another_error(tmp_path, code):
    outer = RuntimeError("refused")
    outer.__cause__ = ValueError("between")
    outer.__cause__.__cause__ = sqlite_error(code)
    assert start_pump_off.unusable(sqlite_error(code), tmp_path)
    assert start_pump_off.unusable(outer, tmp_path)


@pytest.mark.parametrize("number", ["ENOSPC", "EDQUOT", "EROFS", "EIO", "EACCES", "EUCLEAN"])
def test_an_error_of_the_disk_counts_only_for_the_data_folder(tmp_path, number):
    code = getattr(errno, number, None)
    if code is None:
        pytest.skip(f"this system has no {number}")
    inside, outside = str(tmp_path / "daemon.lock"), str(tmp_path.parent / "elsewhere")
    assert start_pump_off.unusable(OSError(code, "x", inside), tmp_path)
    assert start_pump_off.unusable(OSError(code, "x"), tmp_path)  # a write names no file
    assert start_pump_off.unusable(OSError(code, "x", outside), tmp_path) is None


def test_other_errors_do_not_count(tmp_path):
    looped = RuntimeError("a")
    looped.__cause__ = RuntimeError("b")
    looped.__cause__.__cause__ = looped
    others = [
        looped,
        ValueError("a mistake"),
        OSError(errno.EADDRINUSE, "port"),
        FileNotFoundError(errno.ENOENT, "x"),
        sqlite_error(sqlite3.SQLITE_CONSTRAINT),
        sqlite_error(sqlite3.SQLITE_ERROR),
    ]
    assert [start_pump_off.unusable(error, tmp_path) for error in others] == [None] * len(others)


def test_an_ordinary_error_sends_nothing(rig):
    rig.leave(clean="0")
    rig.fail(ValueError("a mistake"))
    assert rig.connections == 0


# --- this computer is the write host --------------------------------------------------------------


@pytest.mark.parametrize("content", [None, "", "  \n", "host-b\n"])
def test_nothing_is_sent_unless_the_host_id_is_the_registered_one(rig, content):
    rig.leave(clean="0")
    path = rig.data / "host_id"
    path.unlink()
    if content is not None:
        path.write_text(content)
    rig.fail()
    assert rig.connections == 0
    assert path.exists() == (content is not None)  # never made here


def test_nothing_is_sent_when_no_host_is_registered(rig):
    rig.leave(clean="0")
    rig.ledger.db.execute("DELETE FROM control_host")
    rig.fail()
    assert rig.connections == 0


def test_nothing_is_sent_for_another_device_than_the_registered_one(rig):
    rig.leave(clean="0")
    rig.ledger.db.execute("UPDATE control_host SET device_id = 'OTHER'")
    rig.fail()
    assert rig.connections == 0


def spoil(rig, name: str) -> None:
    """Overwrite the first page of the table or index ``name`` in the file."""
    sql = "SELECT rootpage FROM sqlite_master WHERE name = ?"
    page = rig.ledger.db.one(sql, (name,))[0]
    rig.ledger.db.close()  # the write-ahead log is in the file now
    with (rig.data / "control.sqlite3").open("r+b") as file:
        file.seek((page - 1) * PAGE)
        file.write(b"\xa5" * PAGE)


def test_nothing_is_sent_when_the_registration_is_damaged(rig):
    rig.leave(clean="0")
    spoil(rig, "control_host")
    rig.fail()
    assert rig.connections == 0


@pytest.mark.parametrize("controls", [True, False])
@pytest.mark.parametrize("table", ["control_meta", "control_actions_state"])  # one is an index
def test_records_that_cannot_be_read_count_only_with_control_on(rig, table, controls):
    rig.leave()
    spoil(rig, table)
    rig.fail(settings=rig.with_settings(controls_enabled=controls))
    if controls:
        assert_only_pump_off(rig)
    else:
        assert rig.connections == 0


# --- does the pump need it? -----------------------------------------------------------------------


@pytest.mark.parametrize("controls", [True, False])
@pytest.mark.parametrize(
    ("state", "channel", "settled", "opens"),
    [
        (ActionState.MAYBE_SENT, Channel.PUMP, None, True),
        (ActionState.UNKNOWN, Channel.PUMP, None, True),
        (ActionState.UNKNOWN, Channel.PUMP, 2.0, False),
        (ActionState.CONFIRMED, Channel.PUMP, None, False),
        (ActionState.PENDING, Channel.PUMP, None, False),
        (ActionState.MAYBE_SENT, Channel.LIGHT, None, False),
    ],
)
def test_an_open_pump_action_sends_with_control_on_or_off(
    rig, controls, state, channel, settled, opens
):
    rig.leave()
    rig.action(state, channel, settled)
    rig.fail(settings=rig.with_settings(controls_enabled=controls))
    if opens:
        assert_only_pump_off(rig)
        assert rig.sim.config["outlet"]["O4"]["mOnOff"] == 0
    else:
        assert rig.connections == 0


@pytest.mark.parametrize("controls", [True, False])
@pytest.mark.parametrize(
    ("left", "opens"),
    [
        ({}, False),  # a proper stop
        ({"clean": "0"}, True),
        ({"clean": ""}, True),  # started before there was a mark
        ({"clean": "", "started": False}, False),  # never used
    ],
)
def test_a_doubt_about_the_last_run_sends_only_with_control_on(rig, controls, left, opens):
    rig.leave(**left)
    rig.fail(settings=rig.with_settings(controls_enabled=controls))
    if opens and controls:
        assert_only_pump_off(rig)
    else:
        assert rig.connections == 0


@pytest.mark.parametrize("controls", [True, False])
@pytest.mark.parametrize("clean", ["0", "1"])
def test_a_stored_interlock_sends_with_control_on_or_off(rig, controls, clean):
    """As a good start does: a pump-off that was read back on leaves only the interlock."""
    rig.leave(clean=clean, interlock=True)
    rig.action(ActionState.FAILED)
    rig.fail(settings=rig.with_settings(controls_enabled=controls))
    assert_only_pump_off(rig)
    assert rig.sim.config["outlet"]["O4"]["mOnOff"] == 0


def test_one_unreadable_action_does_not_hide_an_open_pump_action(rig):
    rig.leave()
    rig.ledger.db.execute(
        "INSERT INTO control_actions VALUES ('bad', '', 'unknown', 1, 'not json')"
    )
    rig.action(ActionState.MAYBE_SENT)
    rig.fail(settings=rig.with_settings(controls_enabled=False))
    assert_only_pump_off(rig)


def test_the_configured_outlet_is_the_one_switched_off(rig):
    rig.leave(clean="0")
    rig.fail(settings=rig.with_settings(pump_outlet=5))
    assert [params["keyPath"] for params in rig.writes] == [["outlet", "O5"]]
    assert rig.writes[0]["O5"]["mOnOff"] == 0


# --- reading without changing ---------------------------------------------------------------------


def digests(folder: Path) -> dict[str, str]:
    files = [folder / name for name in ("control.sqlite3", "control.sqlite3-wal")]
    return {f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in files}


@pytest.fixture
def crashed(rig):
    """The files as a crash leaves them, without the shared-memory file: the pump action is only
    in the write-ahead log, and the file itself still says that the run ended properly."""
    rig.leave()
    rig.ledger.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    rig.action(ActionState.MAYBE_SENT)
    names = ("control.sqlite3", "control.sqlite3-wal")
    kept = {name: (rig.data / name).read_bytes() for name in names}
    rig.ledger.db.close()
    for name, content in kept.items():
        (rig.data / name).write_bytes(content)
    assert b"action-1" not in kept["control.sqlite3"]
    assert not (rig.data / "control.sqlite3-shm").exists()
    return rig


@pytest.fixture
def no_new_files(crashed):
    """The folder takes no new file, so SQLite cannot open the ledger where it is."""
    crashed.data.chmod(0o555)
    uri = (crashed.data / "control.sqlite3").as_uri() + "?mode=ro"
    with pytest.raises(sqlite3.OperationalError):
        sqlite3.connect(uri, uri=True).execute("SELECT * FROM control_meta")
    yield
    crashed.data.chmod(0o700)


def test_reading_the_ledger_changes_no_file(crashed):
    before = digests(crashed.data)
    crashed.fail(settings=crashed.with_settings(controls_enabled=False))
    assert_only_pump_off(crashed)
    assert digests(crashed.data) == before


def test_a_ledger_that_does_not_open_is_read_from_a_copy_with_its_log(crashed, no_new_files):
    before = digests(crashed.data)
    crashed.fail(settings=crashed.with_settings(controls_enabled=False))
    assert_only_pump_off(crashed)
    assert digests(crashed.data) == before
    assert not list(crashed.memory.glob("**/control.sqlite3*"))


@pytest.fixture
def copies(monkeypatch):
    """The names copied, in order; add a name's end to ``refused`` to make its copy fail."""
    real, order, refused = start_pump_off.shutil.copyfile, [], []

    def copyfile(source, target):
        order.append(Path(source).name)
        if any(order[-1].endswith(end) for end in refused):
            raise OSError(errno.EIO, "simulated", str(source))
        return real(source, target)

    monkeypatch.setattr(start_pump_off.shutil, "copyfile", copyfile)
    return order, refused


@pytest.mark.parametrize("end", ["sqlite3", "-wal"])
def test_nothing_is_sent_when_no_whole_copy_can_be_made(crashed, no_new_files, copies, end):
    copies[1].append(end)
    crashed.fail()
    assert crashed.connections == 0
    assert list(crashed.memory.iterdir()) == []


@pytest.fixture
def two_places(crashed, monkeypatch, tmp_path):
    second = tmp_path / "second place"
    second.mkdir()
    monkeypatch.setattr(start_pump_off, "_roots", lambda: [crashed.memory, second])
    return crashed.memory, second


def test_a_partial_copy_is_gone_before_the_next_place_is_tried(
    crashed, no_new_files, two_places, monkeypatch
):
    first, _ = two_places
    real, found = start_pump_off.shutil.copyfile, []

    def copyfile(source, target):
        inside = Path(target).is_relative_to(first)
        if not inside:
            found.append(list(first.iterdir()))
        elif Path(target).name == "control.sqlite3":
            Path(target).write_bytes(b"part of it")
            raise OSError(errno.ENOSPC, "simulated", str(target))
        return real(source, target)

    monkeypatch.setattr(start_pump_off.shutil, "copyfile", copyfile)
    crashed.fail(settings=crashed.with_settings(controls_enabled=False))
    assert found == [[], []]
    assert_only_pump_off(crashed)


def test_a_copy_that_does_not_open_is_tried_in_the_next_place(
    crashed, no_new_files, two_places, monkeypatch
):
    """The copy fits, but the shared-memory file beside it does not."""
    first, second = two_places
    real = sqlite3.connect

    def connect(path, *args, **kwargs):
        if str(path).startswith(str(first)):
            raise sqlite_error(sqlite3.SQLITE_CANTOPEN)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(start_pump_off.sqlite3, "connect", connect)
    crashed.fail(settings=crashed.with_settings(controls_enabled=False))
    assert_only_pump_off(crashed)
    assert not list(first.glob("growbridge-read-*")) + list(second.glob("growbridge-read-*"))


def test_a_copy_left_by_a_killed_start_is_removed(rig, tmp_path):
    rig.leave()
    left = Path(start_pump_off._read_prefix(rig.settings))
    mine, others = rig.memory / f"{left}abc", rig.memory / "growbridge-read-other-abc"
    linked, kept = rig.memory / f"{left}link", tmp_path / "kept"
    for folder in (mine, others, kept):
        folder.mkdir(mode=0o700)
        (folder / "control.sqlite3").write_text("x")
    linked.symlink_to(kept)
    rig.fail()
    assert not mine.exists()
    assert (others / "control.sqlite3").exists() and (kept / "control.sqlite3").exists()


def test_the_copy_takes_the_log_first(crashed, no_new_files, copies):
    """A checkpoint in between moves pages into the file, where the copy still finds them."""
    crashed.fail()
    assert copies[0] == ["control.sqlite3-wal", "control.sqlite3"]
    assert_only_pump_off(crashed)


# --- once per fault -------------------------------------------------------------------------------


def test_after_a_confirmed_pump_off_later_failed_starts_send_nothing(rig):
    rig.leave(clean="0")
    rig.fail()
    rig.sim.external_change("outlet", "O4", mOnOff=1)  # a person, at the panel
    rig.fail()
    rig.fail(sqlite_error(IOERR))
    assert_only_pump_off(rig)
    assert rig.connections == 1 and rig.sim.config["outlet"]["O4"]["mOnOff"] == 1


def test_an_unconfirmed_pump_off_is_tried_twice_and_again_at_the_next_start(rig):
    rig.leave(clean="0")
    rig.sim.ignore_writes = True
    rig.fail()
    assert_only_pump_off(rig, times=2)
    rig.sim.ignore_writes = False
    rig.fail()
    assert_only_pump_off(rig, times=3)
    assert rig.sim.config["outlet"]["O4"]["mOnOff"] == 0


def test_the_mark_holds_only_for_the_outlet_that_was_switched_off(rig):
    rig.leave(clean="0")
    rig.fail(settings=rig.with_settings(pump_outlet=5))
    rig.sim.commands.clear()
    rig.fail()  # the setting was corrected: the pump is on outlet 4
    assert_only_pump_off(rig)
    rig.fail()
    assert_only_pump_off(rig)


@pytest.mark.parametrize("broken", ["_roots", "_folders", "folder_trusted"])
def test_an_error_while_looking_for_the_mark_counts_as_no_mark(rig, monkeypatch, broken):
    rig.leave(clean="0")

    def fails(*_args):
        raise PermissionError("simulated")

    monkeypatch.setattr(start_pump_off, broken, fails)
    rig.fail()
    rig.fail()
    assert_only_pump_off(rig, times=2)


def test_a_good_start_ends_the_fault(rig):
    rig.leave(clean="0")
    rig.fail()
    start_pump_off.forget(rig.settings)
    assert list(rig.memory.iterdir()) == []
    rig.fail()
    assert_only_pump_off(rig, times=2)


def test_a_mark_that_could_not_be_removed_does_not_outlive_the_next_write_right(rig, monkeypatch):
    """No pump goes on without a write right newer than the last start."""
    rig.leave(clean="0")
    rig.fail()
    with monkeypatch.context() as patch:

        def refuse(*_args, **_kwargs):
            raise PermissionError("simulated")

        patch.setattr(Path, "unlink", refuse)
        start_pump_off.forget(rig.settings)  # a good start; it must not fail
    rig.fail()
    assert_only_pump_off(rig)
    rig.grant()
    rig.fail()
    assert_only_pump_off(rig, times=2)


@pytest.mark.parametrize("how", ["link", "open to others", "a file"])
def test_a_folder_that_others_could_have_made_holds_no_mark(rig, tmp_path, how):
    rig.leave(clean="0")
    rig.fail()
    [folder] = rig.memory.iterdir()
    if how == "link":
        folder.rename(tmp_path / "moved")
        folder.symlink_to(tmp_path / "moved")
    elif how == "open to others":
        folder.chmod(0o755)
    else:
        folder.rename(tmp_path / "moved")
        folder.write_text("x")
    rig.fail()
    assert_only_pump_off(rig, times=2)


def test_a_mark_in_another_users_folder_is_not_believed(rig, monkeypatch):
    rig.leave(clean="0")
    rig.fail()
    monkeypatch.setattr(start_pump_off.os, "getuid", lambda: 1)
    rig.fail()
    assert_only_pump_off(rig, times=2)


def test_without_a_place_for_the_mark_every_failed_start_sends(rig, monkeypatch):
    rig.leave(clean="0")
    monkeypatch.setattr(start_pump_off, "_roots", list)
    rig.fail()
    rig.fail()
    assert_only_pump_off(rig, times=2)


def test_two_data_folders_do_not_share_a_mark(rig, tmp_path, monkeypatch):
    rig.leave(clean="0")
    rig.fail()
    (tmp_path / "second").mkdir()
    other = Rig(tmp_path / "second", monkeypatch)
    monkeypatch.setattr(start_pump_off, "_roots", lambda: [rig.memory])
    other.leave(clean="0")
    other.fail()
    other.ledger.db.close()
    assert_only_pump_off(other)


def test_the_places_for_the_mark(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(start_pump_off.tempfile, "gettempdir", lambda: str(tmp_path))
    roots = start_pump_off._roots()
    assert roots[0] == tmp_path and len(set(roots)) == len(roots)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "gone"))

    def none():
        raise FileNotFoundError("no usable temporary directory")

    monkeypatch.setattr(start_pump_off.tempfile, "gettempdir", none)
    assert not [root for root in start_pump_off._roots() if root.is_relative_to(tmp_path)]


def test_a_place_that_cannot_be_looked_at_does_not_hide_the_others(tmp_path, monkeypatch):
    odd, usual = tmp_path / "odd", tmp_path / "usual"
    usual.mkdir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(odd))
    monkeypatch.setattr(start_pump_off.tempfile, "gettempdir", lambda: str(usual))
    real = Path.is_dir

    def is_dir(path, *args, **kwargs):  # Python 3.11 raises here, later versions say False
        if path == odd:
            raise PermissionError(errno.EACCES, "simulated", str(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(Path, "is_dir", is_dir)
    roots = start_pump_off._roots()
    assert odd not in roots and usual in roots


# --- a device that does not answer ----------------------------------------------------------------


@pytest.fixture
def short(monkeypatch):
    monkeypatch.setattr(start_pump_off, "LINK_SECONDS", 0.3)
    monkeypatch.setattr(start_pump_off, "PUMP_OFF_SECONDS", 0.5)
    monkeypatch.setattr(start_pump_off, "CLOSE_SECONDS", 0.3)


async def stuck(*_args):
    await asyncio.Event().wait()


@pytest.mark.parametrize("how", ["refused", "stuck", "unnamed", "writes stuck", "no answer"])
def test_a_device_that_cannot_be_reached_ends_in_time_and_leaves_no_mark(rig, short, how, caplog):
    rig.leave(clean="0")
    if how == "refused":
        rig.sim.refuse_connect = True
    elif how == "stuck":
        rig.sim.connect = stuck
    elif how == "unnamed":
        rig.sim.emit = lambda _message: None
    elif how == "writes stuck":
        rig.sim.send = stuck
    else:
        rig.sim.lose_replies = True
    began = time.monotonic()
    rig.fail()
    assert time.monotonic() - began < 5
    assert "not confirmed" in caplog.text
    assert not list(rig.memory.iterdir())
    if how == "no answer":  # sent and applied, but its answer never came
        assert rig.writes and rig.sim.config["outlet"]["O4"]["mOnOff"] == 0
    else:
        assert rig.writes == []


def test_a_link_that_does_not_close_keeps_the_confirmed_result(rig, short):
    rig.leave(clean="0")
    rig.sim.close = stuck
    began = time.monotonic()
    rig.fail()
    assert time.monotonic() - began < 5
    rig.fail()
    assert_only_pump_off(rig)


def test_an_error_of_this_module_never_comes_out(rig, monkeypatch, caplog):
    rig.leave(clean="0")

    async def broken(_settings):
        raise RuntimeError("a mistake here")

    monkeypatch.setattr(start_pump_off, "_switch_off", broken)
    rig.fail()
    assert "a mistake here" in caplog.text


def test_a_second_try_waits_for_the_link_to_come_back(rig):
    rig.leave(clean="0")
    send, dropped = rig.sim.send, []

    async def drops_once(command):
        if command["method"] == "setConfigField" and not dropped:
            dropped.append(command)
            rig.sim.connected = False
            raise ConnectionError("the link broke")
        await send(command)

    rig.sim.send = drops_once
    rig.fail()
    assert len(dropped) == 1 and rig.connections == 2
    assert_only_pump_off(rig)


def test_the_edges_reports_are_left_for_the_next_good_start(rig):
    acked = []

    async def ack_events():
        acked.append(True)

    rig.sim.edge_events = ({"request_id": "irrigation-1", "sent": True},)
    rig.sim.ack_events = ack_events
    rig.leave(clean="0")
    rig.fail()
    assert_only_pump_off(rig)
    assert acked == []


def test_the_log_says_what_happened(rig, caplog):
    rig.leave(clean="0")
    with caplog.at_level(logging.INFO, logger=start_pump_off.log.name):
        rig.fail()
        rig.fail()
    assert "the service cannot start (disk full)" in caplog.text
    assert "read back off" in caplog.text and "earlier failed start" in caplog.text


# --- the lock file on a disk that takes no write --------------------------------------------------


@pytest.mark.parametrize("held", [False, True])
def test_a_lock_file_that_only_opens_for_reading_is_still_respected(rig, held):
    rig.leave(clean="0")
    path = rig.data / "daemon.lock"
    path.touch()
    with path.open("r") as other:
        if held:
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        error = OSError(errno.EROFS, "Read-only file system", str(path))
        start_pump_off.without_lock_file(rig.settings, path, error)
    if held:
        assert rig.connections == 0
    else:
        assert_only_pump_off(rig)


def test_the_lock_is_held_until_the_pump_off_is_over(rig):
    rig.leave(clean="0")
    path = rig.data / "daemon.lock"
    path.touch()
    send, refused = rig.sim.send, []

    async def looks(command):
        with path.open("r") as other:
            try:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                refused.append(command["method"])
        await send(command)

    rig.sim.send = looks
    start_pump_off.without_lock_file(rig.settings, path, OSError(errno.EROFS, "x", str(path)))
    assert_only_pump_off(rig)
    assert refused == [c["method"] for c in rig.sim.commands]


def test_without_a_lock_file_nothing_is_sent(rig):
    rig.leave(clean="0")
    path = rig.data / "daemon.lock"
    start_pump_off.without_lock_file(rig.settings, path, OSError(errno.EROFS, "x", str(path)))
    assert rig.connections == 0 and not path.exists()


# --- the bridge -----------------------------------------------------------------------------------


async def test_a_bridge_uses_the_store_it_is_given(tmp_path):
    settings = Settings(device=DEVICE, token="x" * 32, data_dir=tmp_path / "none")
    rows = [(1, "light")]

    class Store:
        def pending(self):
            return rows

    store = Store()
    assert Bridge(settings, lambda _: None, SystemClock(), store=store).store is store
    assert not (tmp_path / "none").exists()
