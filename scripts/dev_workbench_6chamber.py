"""One-command launcher for the local 6-chamber simulated DiAGRI multi-bot workbench.

Starts six full-capability simulated growth chambers (``CH-01``..``CH-06``) in a single process
with simulated-chamber L2 governance ready, shared phenotyping imager queueing, fast-forward
simulation ticks, and optional deterministic faults:

- Default ``--assignment free``: all 6 chambers start unlocked/free so ``alice`` and ``bob`` can
  log in and freely claim or release any subset of chambers from the workbench;
- Optional ``--preassign-2-4`` (or ``--assignment 2+4``): preassigns ``CH-01``..``CH-02`` to
  ``alice`` and ``CH-03``..``CH-06`` to ``bob`` with running stages and seeded L2 demo records.

Examples::

    PYTHONPATH=src .venv/bin/python scripts/dev_workbench_6chamber.py
    PYTHONPATH=src .venv/bin/python scripts/dev_workbench_6chamber.py --preassign-2-4 --faults
    PYTHONPATH=src .venv/bin/python scripts/dev_workbench_6chamber.py --port 0 --check-only
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import signal
import sys
import tempfile
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

_REPO_SRC = Path(__file__).resolve().parents[1] / "src"
if _REPO_SRC.is_dir() and str(_REPO_SRC) not in sys.path:
    sys.path.insert(0, str(_REPO_SRC))

from growbridge.api import create_app  # noqa: E402
from growbridge.runtime import build_runtime  # noqa: E402
from growbridge.runtime_agents import run_agents  # noqa: E402
from growbridge.runtime_auto import before_bridge_closes, stop_auto  # noqa: E402
from growbridge.sim.dev_six_chamber import (  # noqa: E402
    AI_MODE_LOCAL,
    ASSIGNMENT_TWO_PLUS_FOUR,
    DEFAULT_AI_MODE,
    DEFAULT_ASSIGNMENT,
    DEFAULT_FAST_FORWARD,
    DEFAULT_HARNESS,
    DEFAULT_PORT,
    DEFAULT_SEED,
    DEFAULT_TEAM_SPEC,
    DEFAULT_USER_A,
    DEFAULT_USER_B,
    SUPPORTED_AI_MODES,
    SUPPORTED_ASSIGNMENTS,
    SUPPORTED_HARNESSES,
    SUPPORTED_TEAM_SPECS,
    SixChamberWorkbench,
    SixChamberWorkbenchConfig,
    agents_workbench_forever,
    assemble_six_chamber_workbench,
    bind_listen_socket,
    format_smoke_summary,
    tick_workbench_forever,
)
from growbridge.workflow.model_actions import ModelActionLedger  # noqa: E402

ALICE_SECRET_ENV = "GROWBRIDGE_DEV_ALICE_SECRET"
BOB_SECRET_ENV = "GROWBRIDGE_DEV_BOB_SECRET"
DEFAULT_CHECK_TICKS = 5
GRACEFUL_SHUTDOWN_SECONDS = 5

log = logging.getLogger(__name__)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Launch a local single-process 6-chamber simulated DiAGRI workbench "
            "(default: all 6 chambers free to claim; pass --preassign-2-4 for 2+4 demo)."
        )
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"HTTP listen port (default: {DEFAULT_PORT}; use 0 to auto-select a free port).",
    )
    parser.add_argument(
        "--assignment",
        default=None,
        choices=SUPPORTED_ASSIGNMENTS,
        help=(
            f"Initial chamber assignment mode (default: {DEFAULT_ASSIGNMENT}; "
            "'free' starts all 6 chambers unlocked for self-claim, "
            "'2+4' preassigns CH-01..CH-02 to alice and CH-03..CH-06 to bob)."
        ),
    )
    parser.add_argument(
        "--preassign-2-4",
        action="store_true",
        help=(
            "Shorthand for --assignment 2+4 (preassign CH-01..CH-02 to alice and "
            "CH-03..CH-06 to bob with running stages and seeded L2 demo records)."
        ),
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help=(
            "Data directory for SQLite databases "
            "(default: fresh temporary directory; e.g. .local/demo/six_chamber to persist)."
        ),
    )
    parser.add_argument(
        "--fast-forward",
        type=float,
        default=DEFAULT_FAST_FORWARD,
        help=(f"Simulated seconds advanced per tick (default: {DEFAULT_FAST_FORWARD:g})."),
    )
    parser.add_argument(
        "--faults",
        action="store_true",
        help="Enable deterministic replayable fault script on 2 chambers (CH-02 and CH-05).",
    )
    parser.add_argument(
        "--harness",
        default=DEFAULT_HARNESS,
        choices=SUPPORTED_HARNESSES,
        help=f"Agent harness runtime (default: {DEFAULT_HARNESS}).",
    )
    parser.add_argument(
        "--team-spec",
        default=DEFAULT_TEAM_SPEC,
        help=(
            "Team specification name or TOML path "
            f"(default: {DEFAULT_TEAM_SPEC}; built-ins: {', '.join(SUPPORTED_TEAM_SPECS)})."
        ),
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=DEFAULT_SEED,
        help=f"Deterministic random seed (default: {DEFAULT_SEED}).",
    )
    parser.add_argument(
        "--ai-mode",
        default=DEFAULT_AI_MODE,
        choices=SUPPORTED_AI_MODES,
        help=(
            f"AI engine mode (default: {DEFAULT_AI_MODE}): "
            "'auto' uses configured live models (--roles/--claude-code/ANTHROPIC_API_KEY) "
            "and otherwise enables the zero-config local guided design engine; "
            "'local' always uses the offline local guided engine; "
            "'live' requires real model credentials."
        ),
    )
    parser.add_argument(
        "--roles",
        type=Path,
        default=None,
        help="Optional TOML file of model role configurations (same format as dev_workbench.py).",
    )
    parser.add_argument(
        "--claude-code",
        action="store_true",
        help=(
            "Run model roles via the local Claude Code CLI (claude -p) when not in --ai-mode local."
        ),
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help=(
            f"Run {DEFAULT_CHECK_TICKS} non-blocking fast-forward ticks, print the 6-chamber "
            "summary, and exit cleanly."
        ),
    )
    parser.add_argument(
        "--smoke-ticks",
        type=int,
        default=None,
        help=(
            "Run N non-blocking fast-forward ticks, print the 6-chamber summary, and exit cleanly."
        ),
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="When using --check-only or --smoke-ticks, emit JSON summary to stdout.",
    )
    return parser


def config_from_args(args: argparse.Namespace, *, data_dir: Path) -> SixChamberWorkbenchConfig:
    alice_secret = os.environ.get(ALICE_SECRET_ENV) or None
    bob_secret = os.environ.get(BOB_SECRET_ENV) or None
    raw_assignment = getattr(args, "assignment", None)
    preassign = bool(getattr(args, "preassign_2_4", False))
    if preassign and raw_assignment is not None and raw_assignment != ASSIGNMENT_TWO_PLUS_FOUR:
        raise ValueError("cannot combine --preassign-2-4 with --assignment free")
    assignment = (
        ASSIGNMENT_TWO_PLUS_FOUR
        if preassign
        else (raw_assignment if raw_assignment is not None else DEFAULT_ASSIGNMENT)
    )
    return SixChamberWorkbenchConfig(
        data_dir=data_dir,
        port=args.port,
        fast_forward=args.fast_forward,
        faults=bool(args.faults),
        harness=args.harness,
        team_spec=args.team_spec,
        seed=args.seed,
        assignment=assignment,
        ai_mode=getattr(args, "ai_mode", DEFAULT_AI_MODE),
        roles_path=getattr(args, "roles", None),
        claude_code=bool(getattr(args, "claude_code", False)),
        user_a=DEFAULT_USER_A,
        user_b=DEFAULT_USER_B,
        user_a_secret=alice_secret,
        user_b_secret=bob_secret,
    )


def _claude_code_client() -> Any:
    """Load the local Claude Code CLI client next to this script (``scripts/`` is not a package)."""
    scripts_dir = str(Path(__file__).resolve().parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    from claude_code_client import ClaudeCodeClient

    return ClaudeCodeClient()


async def build_workbench(
    config: SixChamberWorkbenchConfig,
    *,
    resolved_port: int | None = None,
    on_shutdown: Any = None,
    build_app: bool = True,
    client: Any = None,
    ai_engine_label: str | None = None,
) -> SixChamberWorkbench:
    """Assemble a full ``SixChamberWorkbench`` wired to DiAGRI's real runtime and FastAPI app."""
    eff_client = client
    eff_label = ai_engine_label
    if eff_client is None and config.claude_code and config.ai_mode != AI_MODE_LOCAL:
        eff_client = _claude_code_client()
        eff_label = eff_label or "live (claude-code)"
    return await assemble_six_chamber_workbench(
        config,
        runtime_builder=build_runtime,
        app_builder=create_app if build_app else None,
        model_actions_builder=ModelActionLedger,
        agents_runner=run_agents,
        resolved_port=resolved_port,
        on_shutdown=on_shutdown,
        client=eff_client,
        ai_engine_label=eff_label,
    )


async def run_smoke(
    config: SixChamberWorkbenchConfig,
    *,
    ticks: int,
    emit_json: bool = False,
) -> dict[str, Any]:
    """Run ``ticks`` non-blocking fast-forward ticks, print status summary, and shut down."""
    workbench = await build_workbench(config, build_app=False)
    try:
        summary = await workbench.smoke_run(ticks)
    finally:
        try:
            await stop_auto(workbench.runtime)
        except Exception:
            log.exception("stop_auto failed during smoke shutdown")
        finally:
            await workbench.stop()

    if emit_json:
        print(json.dumps(summary, indent=2, ensure_ascii=False))
    else:
        print(workbench.format_banner())
        print()
        print(format_smoke_summary(summary))
    return summary


def _make_graceful_server(uv_config: Any, on_stop: Callable[[], None] | None = None) -> Any:
    """Create a ``uvicorn.Server`` that unwinds through ``finally`` on both SIGINT and SIGTERM.

    Default ``uvicorn.Server.capture_signals`` re-raises captured stop signals inside ``serve()``;
    on ``SIGTERM`` that terminates the process immediately before ``serve_workbench``'s ``finally``
    closes the remaining 5 chamber bridges, 11 SQLite databases, and temporary data directory.
    """
    import uvicorn
    from uvicorn.server import HANDLED_SIGNALS

    class _GracefulServer(uvicorn.Server):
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

        def handle_exit(self, sig: int, frame: Any) -> None:
            loop = self.stop_loop
            if on_stop is not None and loop is not None and not loop.is_closed():
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(on_stop)
            super().handle_exit(sig, frame)

    return _GracefulServer(uv_config)


async def serve_workbench(
    config: SixChamberWorkbenchConfig,
    *,
    tick_interval_seconds: float = 1.0,
    agent_interval_seconds: float | None = None,
) -> None:
    """Start the 6-chamber workbench HTTP server, background ticker, and agent consumer loop."""
    import uvicorn

    sock, bound_port = bind_listen_socket(config.host, config.port)
    ticker: asyncio.Task[Any] | None = None
    agents_task: asyncio.Task[Any] | None = None
    workbench: SixChamberWorkbench | None = None
    try:
        workbench = await build_workbench(config, resolved_port=bound_port, build_app=False)
        ticker = asyncio.create_task(
            tick_workbench_forever(workbench, interval_seconds=tick_interval_seconds)
        )
        agents_task = asyncio.create_task(
            agents_workbench_forever(workbench, interval_seconds=agent_interval_seconds)
        )
        stopping = before_bridge_closes(workbench.runtime, ticker, agents_task)
        workbench.app = create_app(
            workbench.settings,
            bridge=workbench.runtime.bridge,
            workbench=workbench.router,
            on_shutdown=stopping,
        )
        print(workbench.format_banner(), flush=True)
        print("Press Ctrl+C to stop cleanly.", flush=True)

        uv_config = uvicorn.Config(
            workbench.app,
            host=config.host,
            port=bound_port,
            log_level="info",
            timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_SECONDS,
        )
        close_for_stop = getattr(
            workbench.runtime, "close_for_stop", workbench.runtime.control.close_for_stop
        )
        server = _make_graceful_server(uv_config, on_stop=close_for_stop)
        await server.serve(sockets=[sock])
    finally:
        try:
            background = [task for task in (ticker, agents_task) if task is not None]
            for task in background:
                task.cancel()
            if background:
                await asyncio.gather(*background, return_exceptions=True)
            if sock.fileno() != -1:
                sock.close()
        finally:
            if workbench is not None:
                try:
                    await stop_auto(workbench.runtime)
                except Exception:
                    log.exception("stop_auto failed during workbench shutdown")
                finally:
                    await workbench.stop()


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.smoke_ticks is not None and args.smoke_ticks < 0:
        print(f"error: --smoke-ticks must be >= 0, got {args.smoke_ticks}", file=sys.stderr)
        return 2

    smoke_mode = args.check_only or args.smoke_ticks is not None
    smoke_ticks = (
        args.smoke_ticks
        if args.smoke_ticks is not None
        else (DEFAULT_CHECK_TICKS if args.check_only else 0)
    )

    try:
        if args.data_dir is not None:
            config = config_from_args(args, data_dir=args.data_dir)
            if smoke_mode:
                asyncio.run(run_smoke(config, ticks=smoke_ticks, emit_json=bool(args.json)))
            else:
                asyncio.run(serve_workbench(config))
        else:
            with tempfile.TemporaryDirectory(prefix="diagri-6ch-") as scratch:
                config = config_from_args(args, data_dir=Path(scratch) / "data")
                if smoke_mode:
                    asyncio.run(run_smoke(config, ticks=smoke_ticks, emit_json=bool(args.json)))
                else:
                    asyncio.run(serve_workbench(config))
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError, KeyError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
