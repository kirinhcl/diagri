"""One pump-off when ``serve`` cannot start because a database, or its disk, cannot be used.

A crash during a watering may leave the pump on. A good start switches it off; a start that fails
before that would leave it on for as long as nobody comes. ``serve`` therefore calls this module
once such a start has failed and its own link to the device is closed, while it still holds
``daemon.lock``.

The one command sent here is "pump outlet off": channel and level are constants, and no
``ControlService`` is built. It is sent only when the ledger, read without changing it, names this
computer as the device's write host and does not show the pump to be done with. Nothing is
recorded but log lines: the next good start finds the same doubt and switches the pump off again
under its usual rules. No error leaves this module, so ``serve`` ends with its own.
"""

import asyncio
import contextlib
import errno
import fcntl
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import tempfile
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import NamedTuple, TypeVar

from .archive.db import cannot_write
from .archive.models import ActionState, Channel, RightKind
from .config import Settings
from .control.device import DeviceIO, guarded
from .control.late_ledger import META_CLEAN_STOP, STARTUP
from .control.ledger import FLAG_INTERLOCK
from .service import Bridge
from .store import Store
from .transport import folder_trusted, make_transport

log = logging.getLogger(__name__)
T = TypeVar("T")

LINK_SECONDS = 90.0  # to connect and hear which device it is; the bridge reconnects meanwhile
PUMP_OFF_SECONDS = 40.0  # for all tries, each read back
CLOSE_SECONDS = 30.0
TRIES = 2
POLL_SECONDS = 0.05
READ_SECONDS = 1.0  # how long reading waits for another program's lock
PROTOCOL_VERSION = 1
MARK = "pump-off-confirmed"
CAUSES = {
    "locked": "database locked",
    "full": "disk full",
    "readonly": "no permission to write",
    "io": "disk error",
    "damaged": "database damaged",
}
DISK_ERRORS = {
    errno.ENOSPC: "full",
    errno.EDQUOT: "full",
    errno.EROFS: "readonly",
    errno.EACCES: "readonly",
    errno.EIO: "io",
}
if hasattr(errno, "EUCLEAN"):  # Linux: the file system itself is damaged
    DISK_ERRORS[errno.EUCLEAN] = "io"


class Facts(NamedTuple):
    """What the ledger says; None: that part could not be read."""

    host: str | None  # the registered write host of the device; None: no host is registered
    pump_open: bool | None  # a pump action may have been sent and its result is not known
    interlock: bool | None
    unclean: bool | None  # the last run did not end properly
    last_right: int | None  # the newest write right; no pump goes on without a new one


# --- what ``serve`` calls -------------------------------------------------------------------------


def after_failed_start(
    settings: Settings, error: BaseException, begun: bool | Mapping[str, bool] = False
) -> None:
    """Switch the pump off if ``error`` ended a start and the ledger calls for it. The caller holds
    ``daemon.lock``, and the event loop of the failed start has ended. Raises no error.

    ``begun``: the control service of that start was ready. The ledger's mark is then this start's
    own; a doubt about the run before was stored as the interlock.

    Only when the pump is done with are people told (``start_notice``)."""
    try:
        _after_failed_start(settings, error, begun)
    except Exception:
        log.exception("the service cannot start, and the pump-off failed; check the pump on site")
    _tell(settings, error)


def _tell(settings: Settings, error: BaseException) -> None:
    """Raises no error. The log gets its type only: its text may hold a secret address."""
    try:
        from . import start_notice  # here, so that nothing about it can hold the pump-off back

        start_notice.after_failed_start(settings, error)
    except (Exception, asyncio.CancelledError) as failed:
        log.error("the notice that the service cannot start failed: %s", type(failed).__name__)


def without_lock_file(settings: Settings, path: Path, error: OSError) -> None:
    """The same when ``daemon.lock`` cannot be opened for writing: it is held through a read-only
    handle until the pump-off is over. Nothing is sent when another process holds it, since the
    device is that one's, or when it cannot be opened at all. Raises no error."""
    try:
        with path.open("r") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            after_failed_start(settings, error)
    except OSError as refused:
        log.error("the service cannot start; no pump-off is sent without the lock: %s", refused)


def forget(settings: Settings) -> None:
    """A start succeeded: a later fault needs its own pump-off, and its own notice. The caller
    holds ``daemon.lock``. Raises no error."""
    targets = (
        [settings, *(settings.device_settings(spec.id) for spec in settings.configured_devices())]
        if settings.is_multi_device
        else [settings]
    )
    try:
        for target in targets:
            for folder in _folders(target):
                if folder_trusted(folder, os.getuid()):
                    (folder / MARK).unlink(missing_ok=True)
                    folder.rmdir()
    except Exception:
        log.exception("the mark of an earlier pump-off could not be removed")
    try:
        from . import start_notice

        start_notice.forget(settings)
    except Exception as failed:
        log.error("the note of an earlier notice was not removed: %s", type(failed).__name__)


def unusable(error: BaseException, data_dir: Path) -> str | None:
    """Why the databases or their disk cannot be used, from ``error`` or what caused it; None when
    the start failed for another reason."""
    seen: set[int] = set()
    found: BaseException | None = error
    while found is not None and id(found) not in seen:
        seen.add(id(found))
        cause = cannot_write(found)
        if cause is None and isinstance(found, OSError) and _of_data(found, data_dir):
            cause = DISK_ERRORS.get(found.errno or 0)
        if cause is not None:
            return CAUSES[cause]
        found = found.__cause__
    return None


def _of_data(error: OSError, data_dir: Path) -> bool:
    """Whether the error can be the data folder's: one that names a file elsewhere is not."""
    if not isinstance(error.filename, str | bytes):
        return True
    return Path(os.fsdecode(error.filename)).resolve().is_relative_to(data_dir.resolve())


def _after_failed_start(
    settings: Settings, error: BaseException, begun: bool | Mapping[str, bool]
) -> None:
    why = unusable(error, settings.data_dir)
    if why is None:
        return
    start = f"the service cannot start ({why})"
    host_id = _host_id(settings.data_dir)
    if not settings.is_multi_device:
        was_begun = bool(begun.get(settings.device, False)) if isinstance(begun, Mapping) else begun
        _after_failed_start_one(settings, start, host_id, was_begun)
        return
    pending: list[tuple[Settings, Facts]] = []
    for spec in settings.configured_devices():
        dev_settings = settings.device_settings(spec.id)
        was_begun = bool(begun.get(spec.id, False)) if isinstance(begun, Mapping) else bool(begun)
        checked = _check_device_needs_pump_off(dev_settings, start, host_id, was_begun)
        if checked is not None:
            pending.append((dev_settings, checked))
    if not pending:
        return
    results = asyncio.run(_switch_off_many([dev for dev, _ in pending]))
    for (dev_settings, facts), confirmed in zip(pending, results, strict=True):
        if confirmed:
            log.warning(
                "%s (%s); the pump was switched off and read back off", start, dev_settings.device
            )
            _mark(dev_settings, facts)
        else:
            log.error(
                "%s (%s); the pump-off is not confirmed. Check the pump on site",
                start,
                dev_settings.device,
            )


def _check_device_needs_pump_off(
    settings: Settings, start: str, host_id: str, begun: bool
) -> Facts | None:
    facts = _read_facts(settings) if host_id else None
    if facts is None or facts.host != host_id:
        log.error(
            "%s (%s); no pump-off is sent: this computer could not be read as the device's write "
            "host. Check the pump on site",
            start,
            settings.device,
        )
        return None
    if begun and facts.unclean:
        facts = facts._replace(unclean=False)
    need = _need(facts, settings.controls_enabled)
    if need is None:
        log.warning("%s (%s); no pump-off is sent: nothing calls for one", start, settings.device)
        return None
    if _marked(settings, facts):
        log.warning(
            "%s (%s); the pump was read back off after an earlier failed start",
            start,
            settings.device,
        )
        return None
    log.warning("%s (%s); switching the pump off: %s", start, settings.device, need)
    return facts


def _after_failed_start_one(settings: Settings, start: str, host_id: str, begun: bool) -> None:
    facts = _read_facts(settings) if host_id else None
    if facts is None or facts.host != host_id:
        log.error(
            "%s; no pump-off is sent: this computer could not be read as the device's write "
            "host. Check the pump on site",
            start,
        )
        return
    if begun and facts.unclean:
        facts = facts._replace(unclean=False)
    need = _need(facts, settings.controls_enabled)
    if need is None:
        log.warning("%s; no pump-off is sent: nothing calls for one", start)
        return
    if _marked(settings, facts):
        log.warning("%s; the pump was read back off after an earlier failed start", start)
        return
    log.warning("%s; switching the pump off: %s", start, need)
    if not asyncio.run(_switch_off(settings)):
        log.error("%s; the pump-off is not confirmed. Check the pump on site", start)
        return
    log.warning("%s; the pump was switched off and read back off", start)
    _mark(settings, facts)


async def _switch_off_many(targets: list[Settings]) -> list[bool]:
    """Switch off pumps concurrently across devices so one stalled radio never blocks another."""
    results = await asyncio.gather(*(_switch_off(dev) for dev in targets), return_exceptions=True)
    outcomes: list[bool] = []
    for dev, result in zip(targets, results, strict=True):
        if isinstance(result, Exception):
            log.error("pump-off failed for %s: %s: %s", dev.device, type(result).__name__, result)
            outcomes.append(False)
        else:
            outcomes.append(bool(result))
    return outcomes


# --- what the ledger says -------------------------------------------------------------------------


def _need(facts: Facts, controls: bool) -> str | None:
    """Why the pump must be switched off, as a good start would decide; None: it need not."""
    if facts.pump_open:
        return "a pump action has no known result"
    if facts.interlock:
        return "the pump interlock is set"
    if not controls:  # DiAGRI only reads then: a doubt alone writes nothing
        return None
    if None in (facts.pump_open, facts.interlock, facts.unclean):
        return "the control records cannot be read"
    return "the last run did not end properly" if facts.unclean else None


def _host_id(data_dir: Path) -> str:
    """This computer's id, or "" when there is none to read; it is never made here."""
    try:
        return (data_dir / "host_id").read_text().strip()
    except (OSError, ValueError):
        return ""


def _read_facts(settings: Settings) -> Facts | None:
    """The ledger's facts, from the file itself or else from a copy in the first place where one
    can be read; None when none of them shows whose the device is."""
    _remove_old_copies(settings)
    for opened in _ways_to_open(settings):
        try:
            with opened as db:
                return _facts(db, str(settings.device))
        except (sqlite3.Error, OSError) as error:
            log.warning("the control records could not be read: %s", error)
    return None


def _ways_to_open(settings: Settings) -> Iterator[contextlib.AbstractContextManager]:
    """One after another: the places for a copy are looked for only when one is needed."""
    path = settings.data_dir.absolute() / "control.sqlite3"
    yield _in_place(path)
    for root in _roots():
        yield _copied(path, root, _read_prefix(settings))


def _read_prefix(settings: Settings) -> str:
    return f"growbridge-read-{_key(settings)}-"


def _remove_old_copies(settings: Settings) -> None:
    """Copies left by a start that was killed while it read. They belong to this data folder, and
    ``daemon.lock`` is held, so nobody uses them."""
    try:
        for root in _roots():
            for folder in root.glob(f"{_read_prefix(settings)}*"):
                if folder_trusted(folder, os.getuid()):
                    shutil.rmtree(folder, ignore_errors=True)
    except Exception as error:
        log.warning("an old copy of the control records could not be removed: %s", error)


@contextlib.contextmanager
def _in_place(path: Path) -> Iterator[sqlite3.Connection]:
    """Read only. Not ``immutable``: that would leave out the write-ahead log."""
    uri = path.as_uri() + "?mode=ro"
    with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=READ_SECONDS)) as db:
        yield db


@contextlib.contextmanager
def _copied(path: Path, root: Path, prefix: str) -> Iterator[sqlite3.Connection]:
    """A private copy in ``root``, gone afterwards, also when only a part of it fitted: on a full
    or read-only disk SQLite cannot make the shared-memory file that even reading needs."""
    folder = Path(tempfile.mkdtemp(prefix=prefix, dir=root))  # mode 0700
    try:
        # the log first: what a checkpoint then moves out of it is in the file copied next
        with contextlib.suppress(FileNotFoundError):
            shutil.copyfile(f"{path}-wal", folder / f"{path.name}-wal")
        shutil.copyfile(path, folder / path.name)
        copy = sqlite3.connect(folder / path.name, timeout=READ_SECONDS)
        with contextlib.closing(copy):
            yield copy
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _facts(db: sqlite3.Connection, device: str) -> Facts:
    """Raises when the registration cannot be read; every other part may be missing."""
    row = db.execute("SELECT host_id FROM control_host WHERE device_id = ?", (device,)).fetchone()
    return Facts(
        host=None if row is None else str(row[0]),
        pump_open=_part(lambda: _pump_open(db)),
        interlock=_part(lambda: _meta(db, FLAG_INTERLOCK) == "1"),
        unclean=_part(lambda: _unclean(db)),
        last_right=_part(lambda: _last_right(db)),
    )


def _part(read: Callable[[], T]) -> T | None:
    try:
        return read()
    except (sqlite3.Error, ValueError) as error:
        log.warning("a part of the control records could not be read: %s", error)
        return None


def _meta(db: sqlite3.Connection, key: str) -> str | None:
    row = db.execute("SELECT value FROM control_meta WHERE key = ?", (key,)).fetchone()
    return None if row is None else str(row[0])


def _unclean(db: sqlite3.Connection) -> bool:
    """As ``LateLedger.begin_run`` decides it: a ledger no process has used has nothing to lose."""
    mark = _meta(db, META_CLEAN_STOP)
    if mark:
        return mark != "1"
    sql = "SELECT 1 FROM control_events WHERE kind = ? LIMIT 1"
    return db.execute(sql, (STARTUP,)).fetchone() is not None


def _pump_open(db: sqlite3.Connection) -> bool | None:
    """One record that cannot be read hides no other; alone it leaves the answer open."""
    unread = False
    sql = "SELECT state, record FROM control_actions WHERE state IN (?, ?)"
    for state, text in db.execute(sql, (ActionState.MAYBE_SENT, ActionState.UNKNOWN)):
        try:
            record = json.loads(text)
            pump, settled = record["channel"] == Channel.PUMP, record.get("settled_at")
        except (ValueError, TypeError, KeyError, AttributeError):
            unread = True
            continue
        if pump and (state == ActionState.MAYBE_SENT or settled is None):
            return True
    return None if unread else False


def _last_right(db: sqlite3.Connection) -> int:
    """Protection rights do not count: each start issues one, and none switches the pump on."""
    sql = "SELECT max(number) FROM control_rights WHERE kind != ?"
    return int(db.execute(sql, (RightKind.PROTECTION,)).fetchone()[0] or 0)


# --- the pump-off ---------------------------------------------------------------------------------


async def _switch_off(settings: Settings) -> bool:
    """Whether the pump was switched off and read back off. The bridge keeps its readings in
    memory: its own database may not open either."""
    bridge = Bridge(settings, make_transport, store=Store(Path(":memory:")))
    try:
        await bridge.start()
        async with asyncio.timeout(LINK_SECONDS):
            await _linked(bridge)
        async with asyncio.timeout(PUMP_OFF_SECONDS):
            return await _pump_off(bridge)
    except TimeoutError:
        log.error("the device did not answer in time; last link error: %s", bridge.last_error)
        return False
    finally:
        await _close(bridge)


async def _linked(bridge: Bridge) -> None:
    while not (bridge.connected and bridge.identity and bridge.decoder.version == PROTOCOL_VERSION):
        await asyncio.sleep(POLL_SECONDS)


async def _pump_off(bridge: Bridge) -> bool:
    device = DeviceIO(bridge)
    for _ in range(TRIES):
        await _linked(bridge)  # the link may have broken during the first try
        outcome = await guarded(device.write(Channel.PUMP, 0))
        if outcome.state is ActionState.CONFIRMED:
            return True
        log.warning("the pump-off is not confirmed: %s", outcome.error)
        await asyncio.sleep(bridge.readback_interval)
    return False


async def _close(bridge: Bridge) -> None:
    """Whatever happens here, the result of the pump-off stands."""
    try:
        async with asyncio.timeout(CLOSE_SECONDS):
            await bridge.stop()
    except Exception as error:
        log.warning("the link did not close cleanly: %s: %s", type(error).__name__, error)


# --- once per fault -------------------------------------------------------------------------------


def _roots() -> list[Path]:
    """Where a small file fits although the data disk is full: folders kept in memory first. A
    place that cannot be looked at is left out."""
    named = [os.environ.get("XDG_RUNTIME_DIR", ""), "/dev/shm"]
    with contextlib.suppress(OSError):  # no usable temporary folder
        named.append(tempfile.gettempdir())
    roots: list[Path] = []
    for root in (Path(name) for name in named if name):
        with contextlib.suppress(OSError, ValueError):
            if root not in roots and root.is_absolute() and root.is_dir():
                roots.append(root)
    return roots


def _key(settings: Settings) -> str:
    """Names this data folder and device in a file name."""
    data_dir = settings.data_dir.absolute()
    with contextlib.suppress(OSError, RuntimeError):
        data_dir = data_dir.resolve()
    return hashlib.sha256(f"{data_dir}\n{settings.device}".encode()).hexdigest()[:16]


def memory_folders(settings: Settings, name: str) -> list[Path]:
    """One folder of that name per data folder and device, in each place; none is made here."""
    return [root / f"{name}-{_key(settings)}" for root in _roots()]


def _folders(settings: Settings) -> list[Path]:
    return memory_folders(settings, "growbridge-start")


def _mark_text(settings: Settings, facts: Facts) -> str:
    """Names the outlet that was switched off: after a corrected setting the pump is on another
    one. And the newest write right: even a mark that a good start failed to remove no longer
    counts once a later run could have switched the pump on."""
    outlet = settings.pump_outlet
    return f"pump outlet {outlet} read back off; last write right {facts.last_right}\n"


def _marked(settings: Settings, facts: Facts) -> bool:
    """Any error while looking counts as no mark: it must not hold the pump-off back."""
    text = _mark_text(settings, facts)
    try:
        return any(_holds(folder, text) for folder in _folders(settings))
    except Exception as error:
        log.warning("the mark of an earlier pump-off could not be looked for: %s", error)
        return False


def _holds(folder: Path, text: str) -> bool:
    with contextlib.suppress(OSError, ValueError):
        return folder_trusted(folder, os.getuid()) and (folder / MARK).read_text() == text
    return False


def _mark(settings: Settings, facts: Facts) -> None:
    """Later failed starts of this fault leave the pump alone, so that a person can use it at the
    device's panel. Without a place for the mark each of them sends one more pump-off."""
    try:
        for folder in _folders(settings):
            with contextlib.suppress(OSError):
                folder.mkdir(mode=0o700, exist_ok=True)
                if folder_trusted(folder, os.getuid()):
                    (folder / MARK).write_text(_mark_text(settings, facts))
                    return
    except Exception as error:
        log.warning("the pump-off could not be marked: %s", error)
    log.warning("the pump-off is not marked: the next failed start sends another one")
