"""Every name a sandbox watcher can stop a run with is reported as a limit the workbench knows.

A run's stop is written to the research_runs row before the AnalysisRun is built; a watcher
name with no mapping into StopLimit would only fail there, after the row was written.
"""

from typing import get_args

from growbridge.research import sandbox_limits
from growbridge.research.sandbox_limits import STOPPED_BY, StopLimit


def test_watcher_stop_names_are_typed() -> None:
    assert set(get_args(sandbox_limits.WatchStop)) >= {"timeout", "memory", "memory_unread"}


def test_every_watcher_stop_name_maps_into_stop_limit() -> None:
    limits = set(get_args(StopLimit))
    for name in get_args(sandbox_limits.WatchStop):
        assert STOPPED_BY.get(name, name) in limits, name


def test_stopped_by_only_maps_watcher_names() -> None:
    assert set(STOPPED_BY) <= set(get_args(sandbox_limits.WatchStop))
    assert set(STOPPED_BY.values()) <= set(get_args(StopLimit))
