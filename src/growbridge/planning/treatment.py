"""Does a run sheet apply the treatment its round is allocated? (spec 6.2). Pure functions.

A protocol treatment names factors; a factor whose key is a channel and whose value is a number
is a level the stage must hold, e.g. ``{"light": 70}``. A sheet applies such a factor when the
channel is host-controlled and its timed actions set that level, switching it off (level 0) at
most in between. Holding a channel only through ``retained_level`` is not applying it: that is
the state kept while a stage is paused or offline, never written while it runs.

Without this check a sheet could pass every other check, run, and be reported as a treatment the
device never received.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from growbridge.archive.models import (
    Allocation,
    Channel,
    Ownership,
    ResearchProtocol,
    RunSheet,
    Treatment,
)
from growbridge.outlets import light_powered
from growbridge.planning.daily_hours import (
    DELIVERED_TOLERANCE_MINUTES,
    TOLERANCE_MINUTES,
    TimedSample,
    hours_by_day,
    is_clock_change_day,
    minutes_on,
)
from growbridge.planning.findings import block as _block
from growbridge.planning.findings import treatment_name
from growbridge.planning.requirements import requirements
from growbridge.ports import Finding
from growbridge.vocab import Catalog

OFF = 0
CHANNELS = frozenset(c.value for c in Channel)


def levels(treatment: Treatment) -> dict[Channel, int]:
    """The channel levels a treatment fixes; other factors cannot be checked on a sheet."""
    return {
        Channel(key): int(value)
        for key, value in treatment.factors.items()
        if key in CHANNELS and isinstance(value, int | float) and not isinstance(value, bool)
    }


def allocated(protocol: ResearchProtocol, round_number: int | None) -> Treatment | None:
    """The one treatment of protocol round ``round_number``; None when there is none or several."""
    if round_number is None:
        return None
    ids = {a.treatment_id for a in protocol.allocations if a.round == round_number}
    if len(ids) != 1:
        return None
    (treatment_id,) = ids
    return next((t for t in protocol.treatments if t.id == treatment_id), None)


def unit_of(
    allocations: Sequence[Allocation], round_number: int, position: str
) -> Allocation | None:
    """The allocation a measured ``position`` belongs to in a round, or None.

    A round with one allocation has one unit, so any position is it; otherwise the position
    must name the unit.
    """
    in_round = [a for a in allocations if a.round == round_number]
    if len(in_round) == 1:
        return in_round[0]
    return next((a for a in in_round if a.unit == position), None)


# {kind, channel, level, other}, plus {hours, wanted} for daily_hours: what the console words
Problem = dict[str, object]


def _problem(kind: str, channel: Channel, level: int | None, other: int | None = None) -> Problem:
    return {"kind": kind, "channel": channel.value, "level": level, "other": other}


def _hours_problems(sheet: RunSheet, channel: Channel, wanted: float) -> list[Problem]:
    """The sheet's hours a day for ``channel`` against ``wanted``. The light's power outlet is
    not looked at here, as the level check does not either; only recorded samples show it."""
    plan = sheet.plan(channel)
    if plan is None or plan.ownership is not Ownership.HOST:
        return [_problem("not_host", channel, None)]
    on = minutes_on([t for t in sheet.timed_actions if t.channel is channel])
    if abs(on - wanted * 60) <= TOLERANCE_MINUTES:
        return []
    problem = _problem("daily_hours", channel, None)
    return [{**problem, "hours": on / 60, "wanted": float(wanted)}]


def _problems(sheet: RunSheet, channel: Channel, level: int) -> list[Problem]:
    plan = sheet.plan(channel)
    if plan is None or plan.ownership is not Ownership.HOST:
        return [_problem("not_host", channel, None)]
    written = [t.level for t in sheet.timed_actions if t.channel is channel]
    if level not in written:
        return [_problem("no_action", channel, level)]
    other = sorted({w for w in written if w not in (level, OFF)})
    return [_problem("other_levels", channel, level, w) for w in other]


def applies(sheet: RunSheet, treatment: Treatment, catalog: Catalog | None = None) -> list[Problem]:
    """Why ``sheet`` does not apply ``treatment``; empty when it does."""
    found: list[Problem] = []
    for need in requirements(treatment, catalog):
        if need.measure == "level":
            found += _problems(sheet, need.channel, int(need.value))
        else:
            found += _hours_problems(sheet, need.channel, need.value)
    seen: set[str] = set()
    unique: list[Problem] = []
    for problem in found:  # one light that is not host-controlled is one problem, not two
        if problem["kind"] == "not_host":
            if problem["channel"] in seen:
                continue
            seen.add(str(problem["channel"]))
        unique.append(problem)
    return unique


def _problem_texts(problems: list[Problem]) -> list[str]:
    """The English wording; other levels of one channel read as one list, as before."""
    texts: list[str] = []
    others: dict[object, list[object]] = {}
    for problem in problems:
        channel, level = problem["channel"], problem["level"]
        if problem["kind"] == "not_host":
            texts.append(f"{channel} is not host-controlled")
        elif problem["kind"] == "no_action":
            texts.append(f"no timed action sets {channel} to {level}")
        elif problem["kind"] == "daily_hours":
            texts.append(
                f"{channel} is on {problem['hours']:g} h a day, not {problem['wanted']:g} h"
            )
        else:
            others.setdefault(channel, []).append(problem["other"])
    texts += [f"timed actions also set {channel} to {levels}" for channel, levels in others.items()]
    return texts


def _describe(treatment: Treatment, catalog: Catalog | None = None) -> str:
    fixed = ", ".join(
        f"{n.factor} {int(n.value)}" if n.measure == "level" else f"{n.factor} {n.value:g} h/d"
        for n in requirements(treatment, catalog)
    )
    return f"{treatment.id} ({fixed})"


def check_treatment(
    sheet: RunSheet,
    protocol: ResearchProtocol,
    round_number: int | None,
    catalog: Catalog | None = None,
) -> tuple[Finding, ...]:
    """Blocking when the sheet does not apply the round's treatment, or, when the round has no
    single allocation, none of the protocol's treatments. Nothing to check (no treatment fixes a
    level, or the round's own treatment fixes none): no finding."""
    checkable: Iterable[Treatment] = [t for t in protocol.treatments if requirements(t, catalog)]
    if not checkable:
        return ()
    expected = allocated(protocol, round_number)
    if expected is not None and not requirements(expected, catalog):
        return ()
    if expected is not None:
        problems = applies(sheet, expected, catalog)
        if not problems:
            return ()
        message = (
            f"protocol round {round_number} is allocated treatment {_describe(expected, catalog)}: "
            + "; ".join(_problem_texts(problems))
        )
        finding = _block(
            "treatment_not_applied",
            message,
            round=round_number,
            treatment=treatment_name(expected),
            treatment_id=expected.id,
            problems=problems,
        )
        return (finding,)
    if any(not applies(sheet, t, catalog) for t in checkable):
        return ()
    names = ", ".join(_describe(t, catalog) for t in checkable)
    message = f"the sheet applies none of the protocol's treatments: {names}"
    none = _block(
        "treatment_not_applied",
        message,
        variant="none",
        round=round_number,
        treatments=[treatment_name(t) for t in checkable],
        treatment_ids=[t.id for t in checkable],
    )
    return (none,)


# --- what the device recorded ------------------------------------------------------------------

# the reading block of each level channel in a device sample (as ``control/device.MODULES``);
# the pump is an outlet that is only on or off, so a level factor cannot be read back for it
DEVICE_FIELDS = {Channel.LIGHT: "light", Channel.EXHAUST: "blower", Channel.FAN: "fan"}
MAX_OTHER_SHARE = 0.1  # readings at another non-zero level, beyond which the treatment slipped


def _recorded(data: dict, channel: Channel, light_outlet: int | None = None) -> int | None:
    """The level a sample recorded; a light whose switched outlet ``light_outlet`` is off is
    off (0), and one whose outlet the sample does not show is not recorded."""
    block = data.get(DEVICE_FIELDS[channel])
    level = block.get("level") if isinstance(block, dict) else None
    if not isinstance(level, int | float) or isinstance(level, bool):
        return None
    if channel is Channel.LIGHT:
        powered = light_powered(data, light_outlet)
        if powered is None:
            return None
        if not powered:
            return OFF
    return int(level)


def _level_requirements(
    treatment: Treatment, catalog: Catalog | None
) -> list[tuple[Channel, int, bool]]:
    """The (channel, level, readable) pairs a treatment fixes. Without a catalog these are the
    treatment's channel-named keys that the device reads back; with one, a factor the catalog
    applies through a channel too, and such a factor on a channel the device cannot read is
    listed as not readable rather than dropped."""
    if catalog is None:
        return [(c, v, True) for c, v in levels(treatment).items() if c in DEVICE_FIELDS]
    return [
        (r.channel, int(r.value), r.channel in DEVICE_FIELDS)
        for r in requirements(treatment, catalog)
        if r.measure == "level" and (r.channel in DEVICE_FIELDS or r.factor not in CHANNELS)
    ]


def unread(
    samples: Iterable[dict],
    treatment: Treatment,
    light_outlet: int | None = None,
    catalog: Catalog | None = None,
) -> list[str]:
    """The treatment's level channels for which no sample recorded a level."""
    rows = list(samples)
    found: list[str] = []
    for channel, _, readable in _level_requirements(treatment, catalog):
        if channel.value in found:
            continue
        if not readable or all(_recorded(row, channel, light_outlet) is None for row in rows):
            found.append(channel.value)
    return found


def delivered(
    samples: Iterable[dict],
    treatment: Treatment,
    light_outlet: int | None = None,
    catalog: Catalog | None = None,
) -> list[dict]:
    """Where the recorded readings (sample ``data`` dicts) contradict ``treatment``, as
    ``{channel, kind, level, recorded, share}``: ``never_at`` (the level never showed; ``share``
    is 0) or ``other_share`` (``share`` is the share of readings at other non-zero levels);
    empty when they agree or show nothing (see ``unread``). Off (0) is allowed: a light
    schedule has nights. ``light_outlet`` is the outlet switched with the light, if any; with a
    ``catalog``, factors it applies through a channel are checked like channel-named keys."""
    rows = list(samples)
    problems: list[dict] = []
    for channel, level, readable in _level_requirements(treatment, catalog):
        if not readable:
            continue
        recorded = (_recorded(row, channel, light_outlet) for row in rows)
        seen = [r for r in recorded if r is not None]
        if not seen:
            continue
        item = {"channel": channel.value, "level": level, "recorded": sorted(set(seen))}
        if level not in seen:
            problems.append({**item, "kind": "never_at", "share": 0.0})
            continue
        other = [r for r in seen if r not in (level, OFF)]
        if len(other) > MAX_OTHER_SHARE * len(seen):
            problems.append({**item, "kind": "other_share", "share": len(other) / len(seen)})
    return problems


def _recorded_days(
    samples: Sequence[TimedSample],
    channel: Channel,
    light_outlet: int | None,
    timezone: str,
) -> dict:
    """Hours per complete local day the channel was on, as the samples recorded it."""
    points = [(at, _recorded(dict(data), channel, light_outlet)) for at, data in samples]
    return hours_by_day(points, timezone)


def _hour_requirements(treatment: Treatment, catalog: Catalog | None) -> list:
    return [r for r in requirements(treatment, catalog) if r.measure == "daily_hours"]


def unread_hours(
    samples: Sequence[TimedSample],
    treatment: Treatment,
    catalog: Catalog | None,
    light_outlet: int | None,
    timezone: str,
) -> list[str]:
    """The channels whose hours a day the treatment asks for, but no complete local day of
    samples shows."""
    found: list[str] = []
    for req in _hour_requirements(treatment, catalog):
        if req.channel.value in found:
            continue
        if req.channel not in DEVICE_FIELDS or not _recorded_days(
            samples, req.channel, light_outlet, timezone
        ):
            found.append(req.channel.value)
    return found


def delivered_hours(
    samples: Sequence[TimedSample],
    treatment: Treatment,
    catalog: Catalog | None,
    light_outlet: int | None,
    timezone: str,
) -> list[dict]:
    """Where the recorded hours a day contradict the treatment, as ``{channel, kind:
    "daily_hours", hours, days: [{date, hours[, clock_change]}]}``: the complete local days that
    differ from the wanted ``hours`` by more than ``DELIVERED_TOLERANCE_MINUTES`` (``clock_change``
    marks a day that is not 24 h long, whose real hours count); empty when they agree or no day
    is complete (see ``unread_hours``)."""
    problems: list[dict] = []
    for req in _hour_requirements(treatment, catalog):
        if req.channel not in DEVICE_FIELDS:
            continue
        recorded = _recorded_days(samples, req.channel, light_outlet, timezone)
        off = [
            {
                "date": day.isoformat(),
                "hours": hours,
                **({"clock_change": True} if is_clock_change_day(day, timezone) else {}),
            }
            for day, hours in recorded.items()
            if abs(hours - req.value) * 60 > DELIVERED_TOLERANCE_MINUTES
        ]
        if off:
            problems.append(
                {
                    "channel": req.channel.value,
                    "kind": "daily_hours",
                    "hours": req.value,
                    "days": off,
                }
            )
    return problems
