"""``growbridge serve`` that cannot start on a data folder a crash left in the middle of a watering:
the simulated pump goes off once, and the error and exit status stay those of the failed start.

The folder is what the real runtime had written when its pump was on. Each test runs the real
``serve`` command in this process, with the real runtime over the simulated device; only the
listeners are left out. One test runs the command as a process of its own."""

import asyncio
import fcntl
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent / "e2e"))

from e2e_support import STAGE, World, local
from full_disk_support import FULL, PAGE, Faulty, break_db, sqlite_error

import growbridge.runtime
from growbridge import cli, start_notice, start_pump_off
from growbridge.archive.db import Database
from growbridge.archive.models import Channel, RightKind, SamplingPlan
from growbridge.config import Settings
from growbridge.control.late_space import SIMULATED_BYTES
from growbridge.ports import ActionRequest, Denied, RightScope
from growbridge.service import Bridge
from growbridge.sim.clock import FakeClock
from growbridge.sim.device import SimulatedTransport

RUN = "irrigation-1"
BUILD = growbridge.runtime.build_runtime
UNWRITABLE = ("full", "readonly", "io")


class Site:
    """One computer with its data folder and the simulated device."""

    def __init__(self, tmp_path: Path, monkeypatch):
        self.data = tmp_path / "data"
        self.memory = tmp_path / "memory"
        self.memory.mkdir()
        self.sim = SimulatedTransport()
        self.settings = Settings(
            device="SIMULATED",
            token="x" * 32,
            data_dir=self.data,
            controls_enabled=True,
            auto_research=True,
            pump_cooldown_seconds=0,
            max_pump_seconds=60,
        )
        self.breaks = lambda _runtime: None  # what is wrong once the runtime is built
        self.runtimes = []
        self.served = 0
        real = Bridge.__init__

        def quick(bridge, *args, **kwargs):
            real(bridge, *args, **kwargs)
            bridge.request_timeout, bridge.readback_interval = 0.2, 0.01

        monkeypatch.setattr(Bridge, "__init__", quick)
        monkeypatch.setattr(growbridge.runtime, "RESERVED_BYTES", SIMULATED_BYTES)
        monkeypatch.setattr(growbridge.runtime, "build_runtime", self._build)
        monkeypatch.setattr(cli, "load", lambda _path: self.settings)
        monkeypatch.setattr(cli, "configure_logging", lambda: None)
        monkeypatch.setattr(cli, "_serve_listeners", self._listen)
        monkeypatch.setattr(start_pump_off, "make_transport", lambda _settings: self.sim)
        monkeypatch.setattr(start_pump_off, "_roots", lambda: [self.memory])
        self.told: list[tuple[bool, bool]] = []  # at each notice: pump on, link open
        self.channels = {}
        self.later = 0.0  # added to the clock of the notice
        monkeypatch.setattr(start_notice, "default_channels", lambda: self.channels)
        monkeypatch.setattr(start_notice, "_now", lambda: time.monotonic() + self.later)
        monkeypatch.setattr(sys, "argv", ["growbridge", "serve"])

    def _build(self, settings, **options):
        runtime = BUILD(settings, lambda _settings: self.sim, channels={}, **options)
        self.runtimes.append(runtime)
        self.breaks(runtime)
        return runtime

    async def _listen(self, *_args) -> None:
        """The start is over; the ticks run for a moment, then ``serve`` is stopped."""
        self.served += 1
        await asyncio.sleep(0.5)

    def serve(self) -> None:
        cli.main()

    async def send(self, _text: str) -> str:
        """The site is its own notification channel."""
        self.told.append((self.pump_is_on(), self.sim.connected))
        return "accepted"

    def serve_for_minutes(self, error: type[BaseException]) -> None:
        """Starts that all end with ``error``, with a channel to tell; 40 s between them."""
        self.channels = {"telegram": self}
        for _ in range(4):
            with pytest.raises(error):
                self.serve()
            self.later += 40

    async def _water(self, crash: Path) -> None:
        runtime = BUILD(self.settings, lambda _settings: self.sim, channels={})
        control = runtime.control
        control.register_host()
        await runtime.start()
        scope = RightScope(device_id=control.device_id, channels=(Channel.PUMP,))
        number = control.grant(RightKind.MANUAL, scope, operator="alice")
        request = ActionRequest(
            request_id=RUN, right_number=number, channel=Channel.PUMP, level=1, trigger="t"
        )
        run = asyncio.ensure_future(control.irrigate(request, 60.0))
        async with asyncio.timeout(5):
            await self.sim.on_event.wait()
        shutil.copytree(self.data, crash, ignore=shutil.ignore_patterns("*-shm"))
        control.close_for_stop()
        await run
        await runtime.stop()

    def crash_while_watering(self) -> None:
        crash = self.data.with_name("crash")
        asyncio.run(self._water(crash))
        shutil.rmtree(self.data)
        crash.rename(self.data)
        self._leave()

    def stop_properly(self) -> None:
        async def run() -> None:
            runtime = BUILD(self.settings, lambda _settings: self.sim, channels={})
            runtime.control.register_host()
            await runtime.start()
            await runtime.stop()

        asyncio.run(run())
        self._leave()

    def _leave(self) -> None:
        (self.data / "daemon.lock").touch()
        self.pump_on()
        self.sim.commands.clear()

    def pump_on(self) -> None:
        self.sim.external_change("outlet", "O4", mOnOff=1)

    def pump_is_on(self) -> bool:
        return self.sim.config["outlet"]["O4"]["mOnOff"] == 1

    def writes(self) -> list[dict]:
        return [c["params"] for c in self.sim.commands if c["method"] == "setConfigField"]


def assert_switched_off_once(site) -> None:
    [params] = site.writes()
    assert params["keyPath"] == ["outlet", "O4"] and set(params) == {"keyPath", "O4"}
    assert (params["O4"]["modeType"], params["O4"]["mOnOff"]) == (0, 0)
    assert not site.pump_is_on() and not site.sim.connected


def assert_left_alone(site) -> None:
    assert site.writes() == [] and site.pump_is_on()


def events(site) -> list[str]:
    db = sqlite3.connect(site.data / "control.sqlite3")
    try:
        return [kind for (kind,) in db.execute("SELECT kind FROM control_events ORDER BY id")]
    finally:
        db.close()


@pytest.fixture
def site(tmp_path, monkeypatch):
    made = Site(tmp_path, monkeypatch)
    yield made
    for runtime in made.runtimes:
        for db in runtime.databases:
            db.connection.close()


@pytest.fixture
def crashed(site):
    site.crash_while_watering()
    return site


def spoil_page(path: Path, name: str) -> None:
    """The first page of one table is nonsense; the rest of the file stays as it is."""
    db = sqlite3.connect(path)
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    page = db.execute("SELECT rootpage FROM sqlite_master WHERE name = ?", (name,)).fetchone()[0]
    db.close()
    with path.open("r+b") as file:
        file.seek((page - 1) * PAGE)
        file.write(b"\xa5" * PAGE)


def spoil_file(path: Path) -> None:
    """All of the file is nonsense, and no write-ahead log is left to mend it."""
    path.with_name(path.name + "-wal").unlink(missing_ok=True)
    path.write_bytes(b"\xa5" * PAGE)


# --- the pump goes off ----------------------------------------------------------------------------


@pytest.mark.parametrize("how", UNWRITABLE)
def test_a_control_ledger_that_takes_no_write(crashed, how):
    """It fails in the start, behind the refusal of the control service."""
    crashed.breaks = lambda runtime: break_db(runtime.control.db, how)
    with pytest.raises(Denied) as failed:
        crashed.serve()
    assert isinstance(failed.value.__cause__, sqlite3.Error)
    assert_switched_off_once(crashed)


def test_another_database_that_is_damaged(crashed):
    """It fails while the runtime is built, before any link."""
    spoil_file(crashed.data / "workflow.sqlite3")
    with pytest.raises(sqlite3.DatabaseError) as failed:
        crashed.serve()
    assert failed.value.sqlite_errorcode == sqlite3.SQLITE_NOTADB
    assert_switched_off_once(crashed)


def test_a_control_ledger_damaged_beside_the_registration(crashed):
    spoil_page(crashed.data / "control.sqlite3", "control_rights")
    with pytest.raises((sqlite3.DatabaseError, Denied)):
        crashed.serve()
    assert_switched_off_once(crashed)


@pytest.mark.parametrize("name", ["control", "archive"])
def test_a_database_that_does_not_open(crashed, monkeypatch, name):
    def opens(path):
        if Path(path).stem == name:
            raise sqlite_error(sqlite3.SQLITE_CANTOPEN)
        return Database(path)

    monkeypatch.setattr(growbridge.runtime, "Database", opens)
    with pytest.raises(sqlite3.OperationalError):
        crashed.serve()
    assert_switched_off_once(crashed)


def test_a_workflow_database_that_fails_after_the_control_service_started(crashed):
    crashed.breaks = lambda runtime: Faulty(runtime.workflow.store.db, FULL, lambda *_: True)
    with pytest.raises(sqlite3.OperationalError):
        crashed.serve()
    assert crashed.runtimes[0].control.ready
    assert_switched_off_once(crashed)


@pytest.fixture
def read_only(crashed):
    paths = list(crashed.data.iterdir())
    for path in paths:
        path.chmod(0o555 if path.is_dir() else 0o444)
    crashed.data.chmod(0o555)
    yield crashed
    crashed.data.chmod(0o700)
    for path in paths:
        path.chmod(0o700)


def test_a_folder_that_takes_no_write_at_all(read_only):
    with pytest.raises(PermissionError) as failed:
        read_only.serve()
    assert failed.value.filename.endswith("daemon.lock")
    assert_switched_off_once(read_only)


def test_a_folder_that_takes_no_write_while_another_service_runs(read_only):
    with (read_only.data / "daemon.lock").open("r") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(PermissionError):
            read_only.serve()
    assert_left_alone(read_only)


# --- nothing is sent ------------------------------------------------------------------------------


def test_a_second_service_on_the_same_data(crashed):
    with (crashed.data / "daemon.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(SystemExit) as stopped:
            crashed.serve()
    assert stopped.value.code == 2
    assert_left_alone(crashed)


def test_a_start_that_fails_for_another_reason(crashed):
    def mistake(_runtime):
        raise ValueError("a mistake of the program")

    crashed.breaks = mistake
    with pytest.raises(ValueError, match="a mistake"):
        crashed.serve()
    assert_left_alone(crashed)


@pytest.mark.parametrize("wrong", ["short role token", "one heartbeat"])
def test_a_wrong_configuration(crashed, monkeypatch, wrong):
    if wrong == "short role token":
        monkeypatch.setenv("GROWBRIDGE_ROLE_TOKEN_PLANNER", "short")
    else:
        monkeypatch.setenv("GROWBRIDGE_HEARTBEAT_HOST_URL", "https://example.org/ping")
        monkeypatch.delenv("GROWBRIDGE_HEARTBEAT_RUN_URL", raising=False)
    with pytest.raises(SystemExit):
        crashed.serve()
    assert_left_alone(crashed)


@pytest.mark.parametrize("error", [sqlite_error(FULL), SystemExit(1)])
def test_an_error_after_the_start(crashed, monkeypatch, error):
    """A disk that fills up later, or a port in use: the running service had the pump."""
    calls = []
    monkeypatch.setattr(start_pump_off, "after_failed_start", lambda *a, **k: calls.append(a))

    async def fails(*_args):
        raise error

    monkeypatch.setattr(cli, "_serve_listeners", fails)
    with pytest.raises(type(error)):
        crashed.serve()
    assert calls == []


def test_the_bridge_alone(crashed, monkeypatch):
    """Without the control service there is no registered write host."""
    crashed.settings = crashed.settings.model_copy(update={"auto_research": False})

    def create_app(_settings):
        raise sqlite_error(FULL)

    monkeypatch.setattr("growbridge.api.create_app", create_app)
    with pytest.raises(sqlite3.OperationalError):
        crashed.serve()
    assert_left_alone(crashed)


@pytest.mark.parametrize("how", UNWRITABLE)
def test_a_ledger_after_a_proper_stop(site, how):
    site.stop_properly()
    site.breaks = lambda runtime: break_db(runtime.control.db, how)
    with pytest.raises(Denied):
        site.serve()
    assert_left_alone(site)


def test_a_workflow_database_after_a_proper_stop(site):
    """The start itself had noted already that a run began: no doubt about the last one."""
    site.stop_properly()
    site.breaks = lambda runtime: Faulty(runtime.workflow.store.db, FULL, lambda *_: True)
    with pytest.raises(sqlite3.OperationalError):
        site.serve()
    assert site.runtimes[0].control.ready
    assert_left_alone(site)


# --- one start after another ----------------------------------------------------------------------


def test_a_later_step_that_keeps_failing_after_a_proper_stop(site):
    """The first start leaves the note of a run that did not end, so the second takes that for a
    doubt, as a good start would: one pump-off. The mark then holds for the rest."""
    site.stop_properly()
    site.breaks = lambda runtime: Faulty(runtime.workflow.store.db, FULL, lambda *_: True)
    sent = []
    for _ in range(4):
        site.sim.commands.clear()
        site.pump_on()  # a person, at the panel
        with pytest.raises(sqlite3.OperationalError):
            site.serve()
        sent.append(len(site.writes()))
        if sent[-1]:
            assert_switched_off_once(site)
        else:
            assert_left_alone(site)
    assert sent == [0, 1, 0, 0]


def test_a_ledger_that_stays_unwritable_after_a_proper_stop(site):
    site.stop_properly()
    site.breaks = lambda runtime: break_db(runtime.control.db, "readonly")
    for _ in range(3):
        with pytest.raises(Denied):
            site.serve()
    assert_left_alone(site)


def test_repeated_starts_switch_the_pump_off_once_until_one_succeeds(crashed):
    crashed.breaks = lambda runtime: break_db(runtime.control.db, "readonly")
    for number in range(3):
        with pytest.raises(Denied):
            crashed.serve()
        if number == 0:
            assert_switched_off_once(crashed)
            crashed.pump_on()  # a person, at the panel
    assert len(crashed.writes()) == 1 and crashed.pump_is_on()
    assert list(crashed.memory.iterdir())

    crashed.breaks = lambda _runtime: None
    crashed.serve()

    assert crashed.served == 1 and not list(crashed.memory.iterdir())
    # the good start finds the same doubt: it switches the pump off under its usual rules
    assert len(crashed.writes()) == 2 and not crashed.pump_is_on()
    kinds = events(crashed)
    assert "unclean_start" in kinds and "pump_off" in kinds


def test_the_ledger_holds_no_trace_of_the_pump_off(crashed):
    before = events(crashed)
    crashed.breaks = lambda runtime: break_db(runtime.control.db, "readonly")
    with pytest.raises(Denied):
        crashed.serve()
    assert_switched_off_once(crashed)
    assert events(crashed) == before


@pytest.mark.parametrize("failed_start", [False, True])
async def test_a_stage_resumes_by_itself_the_same_way_afterwards(site, failed_start):
    world = World(site.settings, FakeClock(now=local("10:00")))
    world.sim = site.sim
    first = await world.boot(channels={})
    sampling = SamplingPlan(interval_seconds=300, max_gap_seconds=900)
    long = {"duration_seconds": 2 * 86400, "sampling": sampling, "max_wait_seconds": 3600}
    await world.approved_stage(first, **long)
    await world.beat(first)
    await first.background.close()  # a power cut: nothing says that the run ended
    await first.backups.close()
    await first.bridge.stop()
    first.stopped = True
    for db in first.databases:
        db.close()
    site.pump_on()
    before = len(site.writes())
    if failed_start:
        full = sqlite_error(FULL)
        await asyncio.to_thread(start_pump_off.after_failed_start, site.settings, full)
    assert site.pump_is_on() == (not failed_start)
    assert len(site.writes()) == before + failed_start

    second = await world.boot(channels={})
    assert second.control.interlocked()
    await world.beat(second)
    assert len(site.writes()) == before + failed_start + 1  # the good start's own pump-off
    assert not second.control.interlocked()
    for _ in range(34):
        await world.beat(second, 10.0)

    history = [row["event"] for row in second.workflow.history(STAGE)]
    assert history[-3:] == ["restart", "recovery_exit", "auto_resume"]
    await world.shutdown()


# --- people are told ------------------------------------------------------------------------------


@pytest.mark.parametrize("proper_stop", [False, True])
def test_people_are_told_once_after_the_pump_is_off_and_the_link_closed(site, proper_stop):
    """Also when no pump-off is called for: nothing waters or protects the plants all the same."""
    if proper_stop:
        site.stop_properly()
    else:
        site.crash_while_watering()
    site.breaks = lambda runtime: break_db(runtime.control.db, "readonly")
    site.serve_for_minutes(Denied)
    assert site.told == [(proper_stop, False)]
    if proper_stop:
        assert_left_alone(site)
    else:
        assert_switched_off_once(site)


def test_a_good_start_ends_the_fault_for_the_notice_too(crashed):
    def fails(runtime):
        break_db(runtime.control.db, "readonly")

    crashed.breaks = fails
    crashed.serve_for_minutes(Denied)
    crashed.breaks = lambda _runtime: None
    crashed.serve()
    assert crashed.served == 1 and not list(crashed.memory.iterdir())
    crashed.breaks = fails
    with pytest.raises(Denied):
        crashed.serve()
    assert len(crashed.told) == 1  # not at once
    crashed.serve_for_minutes(Denied)
    assert len(crashed.told) == 2


def test_people_are_told_although_the_pump_off_fails(crashed, monkeypatch):
    async def fails(_settings):
        raise RuntimeError("simulated")

    monkeypatch.setattr(start_pump_off, "_switch_off", fails)
    crashed.breaks = lambda runtime: break_db(runtime.control.db, "readonly")
    crashed.serve_for_minutes(Denied)
    assert crashed.told == [(True, False)]


def test_people_are_told_of_a_folder_that_takes_no_write_at_all(read_only):
    read_only.serve_for_minutes(PermissionError)
    assert read_only.told == [(False, False)]
    assert_switched_off_once(read_only)


@pytest.mark.parametrize(
    ("why", "error"),
    [
        ("configuration", SystemExit),
        ("program", ZeroDivisionError),
        ("after the start", sqlite3.OperationalError),
        ("bridge alone", sqlite3.OperationalError),
    ],
)
def test_nobody_is_told_of_another_end(crashed, monkeypatch, why, error):
    full = sqlite_error(FULL)
    if why == "configuration":
        monkeypatch.setenv("GROWBRIDGE_ROLE_TOKEN_PLANNER", "short")
    elif why == "program":
        crashed.breaks = lambda _runtime: 1 / 0
    elif why == "after the start":

        async def fails(*_args):
            raise full

        monkeypatch.setattr(cli, "_serve_listeners", fails)
    else:
        crashed.settings = crashed.settings.model_copy(update={"auto_research": False})

        def create_app(_settings):
            raise full

        monkeypatch.setattr("growbridge.api.create_app", create_app)
    crashed.serve_for_minutes(error)
    assert crashed.told == []


def test_nobody_is_told_while_another_service_runs(crashed):
    crashed.breaks = lambda runtime: break_db(runtime.control.db, "readonly")
    with (crashed.data / "daemon.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        crashed.serve_for_minutes(SystemExit)
    assert crashed.told == []


# --- as a process ---------------------------------------------------------------------------------

CHILD = """
import functools
import os
import sys
import time
from pathlib import Path
import httpx
import growbridge.runtime
from growbridge import cli, start_notice, start_pump_off
from growbridge.sim.device import SimulatedTransport
def answer(request):  # stands in for the network
    sent = [c for c in sim.commands if c["method"] == "setConfigField"]
    print("notice", request.url.host, "after", len(sent), "writes; link", sim.connected)
    return httpx.Response(200, json={"ok": True})
httpx.AsyncClient = functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(answer))
start_notice._now = lambda: time.monotonic() + float(os.environ.get("LATER", 0))
memory = Path(sys.argv.pop())
sim = SimulatedTransport()
sim.external_change("outlet", "O4", mOnOff=1)
connect = lambda settings: sim  # never a radio, also when this start should succeed
build = growbridge.runtime.build_runtime
growbridge.runtime.build_runtime = functools.partial(build, transport_factory=connect)
cli._serve_listeners = lambda *args: sys.exit("the start succeeded")
start_pump_off.make_transport = connect
start_pump_off._roots = lambda: [memory]
try:
    cli.main()
finally:
    writes = [c["params"] for c in sim.commands if c["method"] == "setConfigField"]
    print("writes", [(w["keyPath"], w["O4"]["mOnOff"]) for w in writes])
"""


def run_process(crashed, tmp_path, **extra) -> subprocess.CompletedProcess:
    """``serve`` as a process of its own; it must end as the failed start does."""
    config = tmp_path / "config.toml"
    config.write_text(
        f'device = "SIMULATED"\ntoken = "{"x" * 32}"\ndata_dir = "{crashed.data}"\n'
        "controls_enabled = true\nauto_research = true\n"
    )
    config.chmod(0o600)
    env = {name: value for name, value in os.environ.items() if not name.startswith("GROWBRIDGE_")}
    child = subprocess.run(
        [sys.executable, "-c", CHILD, "--config", str(config), "serve", str(crashed.memory)],
        env=env | extra,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert child.returncode == 1, child.stderr
    assert child.stderr.rstrip().endswith("DatabaseError: file is not a database")
    return child


def test_the_process_ends_with_the_error_and_the_status_of_the_failed_start(crashed, tmp_path):
    spoil_file(crashed.data / "archive.sqlite3")
    child = run_process(crashed, tmp_path)
    assert child.stdout.strip() == "writes [(['outlet', 'O4'], 0)]", child.stderr
    assert "the pump was switched off and read back off" in child.stderr


def test_the_process_switches_the_pump_off_then_tells_people_and_keeps_secrets(crashed, tmp_path):
    """With the real Telegram channel over a stand-in for the network."""
    spoil_file(crashed.data / "archive.sqlite3")
    secret, chat = "0:made-up-bot-token", "-100777001"
    env = {"GROWBRIDGE_TELEGRAM_TOKEN": secret, "GROWBRIDGE_TELEGRAM_CHAT_IDS": chat}
    first = run_process(crashed, tmp_path, **env)
    assert "notice" not in first.stdout
    for file in crashed.memory.glob("growbridge-start-*/*"):
        file.unlink()  # as after a pump-off that was not confirmed: this start sends one again
    second = run_process(crashed, tmp_path, **env, LATER="61")
    assert second.stdout.splitlines() == [
        "notice api.telegram.org after 1 writes; link False",
        "writes [(['outlet', 'O4'], 0)]",
    ], second.stderr
    third = run_process(crashed, tmp_path, **env, LATER="122")
    assert "notice" not in third.stdout
    markers = [file.read_text() for file in crashed.memory.glob("*/*")]
    assert len(markers) == 2  # the pump-off's mark and the notice's
    for private in (secret, chat, "x" * 32, "api.telegram.org"):
        assert private not in "".join([first.stderr, second.stderr, third.stderr, *markers])
