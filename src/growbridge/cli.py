import argparse
import asyncio
import contextlib
import fcntl
import getpass
import json
import logging
import os
import signal
import sqlite3
import sys
import threading
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path

from . import __version__
from .config import default_config, initialize, load
from .logging_setup import configure_logging
from .trace_cli import add_trace_parser, run_trace

ROLE_TOKEN_PREFIX = "GROWBRIDGE_ROLE_TOKEN_"
TICK_SECONDS = 1.0
AGENT_SECONDS = 30.0
# at a stop each listener's requests get this long to finish, then they are cancelled: with
# runtime_auto.SHUTDOWN_HOOK_SECONDS it stays below the services' TimeoutStopSec
GRACEFUL_SHUTDOWN_SECONDS = 5
log = logging.getLogger(__name__)


def role_tokens_from_env(environ: Mapping[str, str]) -> dict[str, str]:
    """Model-role tokens come only from ``GROWBRIDGE_ROLE_TOKEN_<ROLE>``; empty ones are ignored."""
    tokens = {}
    for key, value in environ.items():
        role = key.removeprefix(ROLE_TOKEN_PREFIX).lower()
        if key.startswith(ROLE_TOKEN_PREFIX) and role and value:
            tokens[role] = value
    return tokens


def _add_operator(parser, settings, name: str, admin: bool = False) -> None:
    from .archive.clock import SystemClock
    from .archive.db import Database
    from .runtime import private_dir
    from .workbench.auth import MIN_SECRET_LENGTH, Operators

    secret = getpass.getpass("Operator secret: ")
    if len(secret) < MIN_SECRET_LENGTH:
        parser.error(f"the secret needs at least {MIN_SECRET_LENGTH} characters")
    if getpass.getpass("Repeat secret: ") != secret:
        parser.error("the two entries differ")
    db = Database(private_dir(settings.data_dir) / "workflow.sqlite3")
    try:
        Operators(db, SystemClock()).add(name, secret, "admin" if admin else "user")
    except ValueError as error:
        parser.error(str(error))
    finally:
        db.close()
    print(f"Operator added: {name}")


def _register_host(parser, settings) -> None:
    from .ports import Denied
    from .runtime import register_write_host

    try:
        host_id = register_write_host(settings)
    except Denied as error:
        parser.error(str(error))
    print(f"Write host registered: {host_id}")


async def _bump_recovery(settings, reason: str) -> int:
    from .runtime import build_runtime

    runtime = build_runtime(settings)
    try:
        return await runtime.bump_recovery(reason)
    finally:
        await runtime.stop()


def _recovery_bump(parser, settings, reason: str) -> None:
    """Offline only: the daemon lock must be free, and it is held while the number changes."""
    from .runtime import private_dir

    with (private_dir(settings.data_dir) / "daemon.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("a daemon is running on this data directory; stop it first")
        number = asyncio.run(_bump_recovery(settings, reason))
    print(f"Recovery number is now {number}; confirm the safety config and review live stages")


async def _tick_forever(runtime) -> None:
    while True:
        await runtime.tick()  # every step guards itself; a failure becomes an alert
        await asyncio.sleep(TICK_SECONDS)


def model_client_or_none(runtime):
    """The Anthropic client, or ``None`` (with a warning and an alert) when it cannot be built.

    The SDK is an optional extra and credentials come from the environment, so failure is normal.
    """
    try:
        from .agents.llm import AnthropicClient

        return AnthropicClient()
    except Exception as error:
        log.warning("model roles are off: %s: %s", type(error).__name__, error)
        message = f"Model roles are off: {type(error).__name__}: {error}"
        runtime.alert("model_client", "anthropic", message, code="model_client")
        return None


async def _agents_forever(runtime, client) -> None:
    while True:
        await runtime.run_agents(client)  # a failing task becomes an alert, never an exception
        await asyncio.sleep(AGENT_SECONDS)


def _server_class(stop_signals: list[int] | None, on_stop: Callable[[], None] | None = None):
    """uvicorn's server, or, given a list, one that records the stop signals it receives there
    instead of raising them again when it returns, so the caller can finish its own stop first.
    ``on_stop`` is scheduled on the event loop once per signal (never called inside the signal
    handler); uvicorn's own handling still follows, so a second signal still forces the exit."""
    import uvicorn
    from uvicorn.server import HANDLED_SIGNALS

    if stop_signals is None:
        return uvicorn.Server

    class HoldsStopSignals(uvicorn.Server):
        stop_loop: asyncio.AbstractEventLoop | None = None

        @contextlib.contextmanager
        def capture_signals(self):
            if threading.current_thread() is not threading.main_thread():
                yield
                return
            self.stop_loop = asyncio.get_running_loop()
            original = {sig: signal.signal(sig, self.handle_exit) for sig in HANDLED_SIGNALS}
            try:
                yield
            finally:
                for sig, handler in original.items():
                    signal.signal(sig, handler)

        def handle_exit(self, sig, frame) -> None:
            stop_signals.append(sig)
            if on_stop is not None and self.stop_loop is not None:
                self.stop_loop.call_soon_threadsafe(on_stop)
            super().handle_exit(sig, frame)

    return HoldsStopSignals


def _raise_again(stop_signals: list[int]) -> None:
    """End the process the way the held stop signals end it, last one first (as uvicorn does)."""
    for signum in reversed(stop_signals):
        signal.raise_signal(signum)


class _once:
    """``hook`` run at most once to its end: a later call waits for the first call's run instead
    of starting another, and returns normally when that run has ended; a run that was cancelled
    before its end is started again. Cancelling a caller cancels the run it waits for, so a
    further stop signal still ends the process. A run that fails is logged once and raised to no
    caller, so what follows each call (the bridge stop, the runtime stop) still happens; ``failed``
    then tells the caller, which decides the exit status."""

    def __init__(self, hook: Callable[[], Awaitable[None]]):
        self._hook = hook
        self._run: asyncio.Future[None] | None = None
        self.failed = False

    async def _logged(self) -> None:
        try:
            await self._hook()
        except Exception:  # the traceback names the error
            self.failed = True
            log.exception(
                "the shutdown hook failed; the bridge and the runtime stop anyway: an automatic "
                "irrigation in flight, its pump may still be on"
            )

    async def __call__(self) -> None:
        if self._run is None or self._run.cancelled():
            self._run = asyncio.ensure_future(self._logged())
        await self._run


async def _serve_listeners(
    app,
    settings,
    stop_signals: list[int] | None = None,
    on_stop: Callable[[], None] | None = None,
) -> None:
    """The loopback listener (behind the overlay proxy), plus the on-site listener when both
    ``lan_bind`` and ``lan_port`` are set. The entry of a request follows the listener that
    accepted it, so both serve the same app in this one event loop.

    The loopback listener owns the signals and the lifespan. On a stop (SIGTERM, SIGINT) the
    on-site listener drains first, then the loopback one, each for at most
    ``GRACEFUL_SHUTDOWN_SECONDS``; only then does the lifespan shutdown run the shutdown hook and
    stop the bridge, so no request still runs on a stopped bridge. Without ``stop_signals``
    uvicorn raises the signal again when the loopback listener returns, so nothing after it runs
    on a signalled stop; with it, the signals are appended there and this returns normally, and
    the caller raises them again (``_raise_again``) once its own stop is done. ``on_stop`` runs
    on the loop as each stop signal arrives (``_server_class``)."""
    import uvicorn

    server = _server_class(stop_signals, on_stop)

    def config(host: str, port: int, **extra) -> "uvicorn.Config":
        return uvicorn.Config(
            app,
            host=host,
            port=port,
            log_level="info",
            timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_SECONDS,
            **extra,
        )

    if not (settings.lan_bind and settings.lan_port):
        await server(config("127.0.0.1", settings.port)).serve()
        return
    lan = uvicorn.Server(config(settings.lan_bind, settings.lan_port, lifespan="off"))
    lan.capture_signals = contextlib.nullcontext  # the main server owns the signals
    lan_task = asyncio.create_task(lan.serve())

    async def drain_on_site() -> None:
        lan.should_exit = True
        await asyncio.gather(lan_task, return_exceptions=True)

    class DrainsOnSiteFirst(server):
        async def shutdown(self, sockets=None) -> None:
            await drain_on_site()
            await super().shutdown(sockets)

    try:
        await DrainsOnSiteFirst(config("127.0.0.1", settings.port)).serve()
    finally:
        await drain_on_site()  # when the loopback listener ended without its shutdown


class _Start:
    """How far the start of the runtime got, for ``_run_auto_research``."""

    control = None  # the control service, once the runtime is about to start
    controls: tuple = ()
    done = False


def _run_auto_research(settings) -> None:
    """``serve`` with automatic research: a stop signal ends the process only after the runtime
    stopped (backups finished, databases closed), still with that signal's usual exit status.

    A start that fails because a database cannot be used switches the pump off once if it may be
    on (``start_pump_off``), then ends with its own error. The caller holds ``daemon.lock``."""
    from . import start_pump_off

    start = _Start()
    try:
        stop_signals = asyncio.run(_serve_auto_research(settings, start))
    except Exception as error:
        if not start.done:
            if len(start.controls) > 1:
                begun: bool | dict[str, bool] = {
                    ctrl.device_id: getattr(ctrl, "ready", False) for ctrl in start.controls
                }
            else:
                begun = getattr(start.control, "ready", False)
            start_pump_off.after_failed_start(settings, error, begun)
        raise
    _raise_again(stop_signals)


async def _serve_auto_research(settings, start: _Start | None = None) -> list[int]:
    """Serve until stopped; return the stop signals held back meanwhile (see ``_raise_again``).
    ``start`` learns how far the start got.

    On a stop the lifespan shutdown runs the shutdown hook, then stops the bridge; uvicorn's
    re-raise of the signal is held back, so the ``finally`` here then stops the runtime."""
    from . import start_pump_off
    from .api import create_app
    from .runtime import build_runtime
    from .runtime_auto import before_bridge_closes
    from .runtime_compute import ComputeConfigError, compute_options, install_input_guard
    from .runtime_heartbeat import heartbeats_from_env

    try:  # one heartbeat URL without the other would watch only half of the failures
        heartbeats = heartbeats_from_env()
    except ValueError as error:
        raise SystemExit(f"growbridge: {error}") from error
    try:  # compute starts only when completely configured; a bad template stops the daemon
        compute = compute_options(settings, os.environ)
    except ComputeConfigError as error:
        raise SystemExit(f"growbridge: {error}") from error
    runtime = build_runtime(settings, heartbeats=heartbeats, **compute)
    install_input_guard(runtime)  # a model names inputs: only own-project snapshots may leave
    client = model_client_or_none(runtime) if settings.roles else None
    try:  # a too-short role token stops the daemon before anything starts
        router = runtime.workbench(role_tokens_from_env(os.environ), client=client)
    except ValueError as error:
        raise SystemExit(f"growbridge: {error}") from error
    start = start or _Start()
    start.control = runtime.control
    cells = getattr(runtime, "cells", None) or {}
    start.controls = tuple(cell.control for cell in cells.values()) if cells else (runtime.control,)
    await runtime.start()
    start.done = True
    start_pump_off.forget(settings)  # before any pump run can start
    ticker = asyncio.create_task(_tick_forever(runtime))
    agents = None if client is None else asyncio.create_task(_agents_forever(runtime, client))
    # the lifespan shutdown (uvicorn runs it on SIGTERM and SIGINT) stops the ticker and an
    # automatic run in flight before it stops the bridge, so that run's pump-off goes out; a
    # second Ctrl-C while the listeners drain skips the lifespan shutdown, so the ``finally``
    # below calls the same hook (once: a later call waits for the first one's run)
    stopping = _once(before_bridge_closes(runtime, ticker))
    app = create_app(settings, bridge=runtime.bridge, workbench=router, on_shutdown=stopping)
    stop_signals: list[int] = []
    close_for_stop = getattr(runtime, "close_for_stop", runtime.control.close_for_stop)
    try:
        # each stop signal ends pump runs in flight across every device at once
        await _serve_listeners(app, settings, stop_signals, close_for_stop)
    finally:
        background = [t for t in (ticker, agents) if t is not None]
        for background_task in background:
            background_task.cancel()
        await asyncio.gather(*background, return_exceptions=True)
        try:
            await stopping()  # done by then unless the lifespan shutdown was skipped
        finally:
            await runtime.stop()
    if stopping.failed and not stop_signals:  # no signal's status to keep: show the failure
        raise SystemExit(1)
    return stop_signals


def _open_lock(settings):
    """The lock file of ``serve``. On a disk that takes no write the start ends here, with the
    error of this open."""
    path = settings.data_dir / "daemon.lock"
    try:
        return path.open("w")
    except OSError as error:
        if settings.auto_research:
            from . import start_pump_off

            configure_logging()
            start_pump_off.without_lock_file(settings, path, error)
        raise


def _export_dataset(settings, args) -> None:
    from .dataset.command import export_dataset
    from .dataset.source import ExportRefused

    try:
        summary = export_dataset(
            settings.data_dir,
            args.snapshot,
            args.out,
            args.licence.strip(),
            args.creator.strip(),
            (args.url or "").strip() or None,
            __version__,
        )
    except ExportRefused as refused:
        print(f"export refused: {refused}", file=sys.stderr)
        raise SystemExit(1) from None
    report = {"out": str(summary.out), "rows": dict(summary.rows), "counts": dict(summary.counts)}
    print(json.dumps(report, ensure_ascii=False, indent=2))


FOLD_REMINDER = (
    "Do not change the defining fields (id, kind, quantity, unit, method, min, max) of a "
    "folded entry before committing; labels and refs may change."
)


def _catalog_fold(settings, vocab_dir: Path) -> int:
    from .archive.db import Database
    from .vocab.catalog import CatalogError
    from .vocab.fold import fold_entries, write_folded
    from .vocab.proposals import read_confirmed_entries

    path = Path(settings.data_dir) / "workflow.sqlite3"
    if not path.is_file():
        print(f"no workflow database at {path}", file=sys.stderr)
        return 1
    toml_path, lock_path = vocab_dir / "catalog.toml", vocab_dir / "catalog.lock.json"
    try:
        db = Database(path)
        try:
            entries = read_confirmed_entries(db)
        finally:
            db.close()
        result = fold_entries(
            toml_path.read_text(encoding="utf-8"),
            json.loads(lock_path.read_text(encoding="utf-8")),
            entries,
        )
        if result.folded:
            write_folded(toml_path, lock_path, result)
    except (OSError, ValueError, CatalogError, sqlite3.Error) as error:
        print(f"catalog fold refused: {error}", file=sys.stderr)
        return 1
    for variable_id in result.folded:
        print(f"folded: {variable_id}")
    for conflict in result.skipped:
        print(f"skipped: {conflict.variable_id} ({conflict.clash}) {conflict.detail}")
    if result.folded:
        print(FOLD_REMINDER)
    return 1 if result.skipped else 0


def build_parser() -> argparse.ArgumentParser:
    """The command line: global options and every subcommand (the wiki's CLI reference is
    checked against it)."""
    parser = argparse.ArgumentParser(description="Local Spider Farmer BLE service and MCP tools")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--config", type=Path, default=default_config())
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser(
        "init", help="Create private configuration without overwriting existing files"
    )
    init.add_argument(
        "--device", required=True, help="Address/UUID returned by scan on this machine"
    )
    init.add_argument("--enable-controls", action="store_true")
    sub.add_parser("scan", help="Scan nearby Spider Farmer devices")
    sub.add_parser("serve", help="Run the single-owner BLE service and loopback HTTP API")
    sub.add_parser("mcp", help="Run MCP over stdio; connects to the already-running daemon")
    sub.add_parser("status", help="Read current daemon state")
    dashboard = sub.add_parser(
        "dashboard", help="Open the local dashboard with a one-use connection link"
    )
    dashboard.add_argument(
        "--no-open",
        action="store_true",
        help="Print the short-lived link instead of opening a browser",
    )
    operator = sub.add_parser("operator", help="Manage workbench operators (auto_research)")
    operator_sub = operator.add_subparsers(dest="operator_command", required=True)
    add = operator_sub.add_parser(
        "add", help="Add an operator; the secret is asked for, not passed"
    )
    add.add_argument("name")
    add.add_argument("--admin", action="store_true", help="Make the operator an administrator")
    host = sub.add_parser("host", help="Manage the write host of this device (auto_research)")
    host_sub = host.add_subparsers(dest="host_command", required=True)
    host_sub.add_parser("register", help="Make this machine the registered write host")
    recovery = sub.add_parser("recovery", help="Recovery number after a restore or host change")
    recovery_sub = recovery.add_subparsers(dest="recovery_command", required=True)
    bump = recovery_sub.add_parser("bump", help="Raise the recovery number (daemon stopped)")
    bump.add_argument("--reason", required=True, help="Why: restore, host change, ...")
    export = sub.add_parser(
        "export-dataset", help="Write the training dataset of a frozen snapshot (read-only)"
    )
    export.add_argument("--snapshot", required=True, help="Snapshot id")
    export.add_argument("--out", required=True, type=Path, help="New directory to write")
    export.add_argument("--licence", required=True, help="Licence the dataset is released under")
    export.add_argument("--creator", required=True, help="Creator named in the metadata")
    export.add_argument("--url", help="Where the dataset is published, if anywhere")
    catalog = sub.add_parser("catalog", help="Maintain the packaged variable catalog")
    catalog_sub = catalog.add_subparsers(dest="catalog_command", required=True)
    fold = catalog_sub.add_parser(
        "fold", help="Write confirmed local entries into catalog.toml and its lock for a release"
    )
    fold.add_argument(
        "--vocab-dir",
        required=True,
        type=Path,
        help="Folder with catalog.toml and catalog.lock.json",
    )
    sub.add_parser("simulate", help="Run a short simulated stage (no radio, no network)")
    add_trace_parser(sub)
    return parser


def main():
    parser = build_parser()
    args = parser.parse_args()
    os.umask(0o077)
    if args.command == "init":
        initialize(args.config, args.device, args.enable_controls)
        print(f"Configuration created: {args.config}")
        return
    if args.command == "scan":
        from .transport import scan_devices

        data_dir = Path.home() / ".local" / "share" / "spiderfarmer-growbridge"
        data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        print(json.dumps(asyncio.run(scan_devices(data_dir)), ensure_ascii=False, indent=2))
        return
    if args.command == "simulate":
        from .runtime import simulate_stage

        print(json.dumps(asyncio.run(simulate_stage()), ensure_ascii=False, indent=2))
        return
    if args.command == "trace":
        raise SystemExit(run_trace(args, lambda: load(args.config)))
    settings = load(args.config)
    if args.command == "export-dataset":
        _export_dataset(settings, args)
    elif args.command == "catalog":
        if code := _catalog_fold(settings, args.vocab_dir):
            raise SystemExit(code)
    elif args.command == "operator":
        _add_operator(parser, settings, args.name, args.admin)
    elif args.command == "host":
        _register_host(parser, settings)
    elif args.command == "recovery":
        _recovery_bump(parser, settings, args.reason)
    elif args.command == "dashboard":
        import webbrowser

        from .client import Client

        result = asyncio.run(Client(settings).call("POST", "/ui/session"))
        url = settings.url + "/#session=" + result["code"]
        if args.no_open:
            print(url)
        else:
            webbrowser.open(url)
            print("Dashboard opened. Connection link expires in 60 seconds.")
    elif args.command == "mcp":
        from .mcp_server import create_mcp

        create_mcp(settings).run(transport="stdio")
    elif args.command == "status":
        from .client import Client

        print(
            json.dumps(
                asyncio.run(Client(settings).call("GET", "/status")), ensure_ascii=False, indent=2
            )
        )
    elif args.command == "serve":
        import uvicorn

        from .api import create_app

        settings.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        with _open_lock(settings) as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                parser.error("A daemon already owns this data directory")
            configure_logging()  # also keeps httpx from logging request URLs (secrets)
            if settings.auto_research:
                _run_auto_research(settings)
                return
            uvicorn.run(
                create_app(settings), host="127.0.0.1", port=settings.port, log_level="info"
            )


if __name__ == "__main__":
    main()
