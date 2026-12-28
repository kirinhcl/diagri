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

import math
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
from growbridge.planning.requirements import CHANNELS, Requirement, requirements
from growbridge.ports import Finding
from growbridge.vocab import Catalog

OFF = 0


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


def _problem(
    kind: str, channel: Channel, level: int | float | str | None, other: int | None = None
) -> Problem:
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


def _problems(sheet: RunSheet, need: Requirement) -> list[Problem]:
    plan = sheet.plan(need.channel)
    if plan is None or plan.ownership is not Ownership.HOST:
        return [_problem("not_host", need.channel, None)]
    written = [t.level for t in sheet.timed_actions if t.channel is need.channel]
    held = _held(need)
    if held not in written:
        return [_problem("no_action", need.channel, need.level)]
    other = sorted({w for w in written if w not in (held, OFF)})
    return [_problem("other_levels", need.channel, need.level, w) for w in other]


def _held(need: Requirement) -> int:
    """The level a sheet must hold not to be blocked. For 70.5, which only a protocol stored
    before such levels were refused can ask for, it is 70: sheets at 70 were approved and may be
    running. It is never shown or taken as 70.5: ``_unsettable`` reports the difference."""
    return int(need.value)


def applies(sheet: RunSheet, treatment: Treatment, catalog: Catalog | None = None) -> list[Problem]:
    """Why ``sheet`` must be held up for not applying the numbers of ``treatment``; empty when
    nothing holds it up. What no sheet could apply exactly is found by ``_unsettable``."""
    found: list[Problem] = []
    for need in requirements(treatment, catalog):
        if not need.comparable:
            continue
        if need.measure == "level":
            found += _problems(sheet, need)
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


def _unsettable(sheet: RunSheet, treatment: Treatment, catalog: Catalog | None) -> list[Problem]:
    """The device-applied factors of ``treatment`` whose value the device cannot be set to, a text
    or a fractional level (a protocol stored before such values were refused): no sheet can be
    shown to apply them. A fractional level ``applies`` already reports is not repeated."""
    found: list[Problem] = []
    for need in requirements(treatment, catalog):
        if need.settable:
            continue
        if need.measure == "level":
            blocking = _problems(sheet, need) if need.comparable else []
            if all(problem["kind"] == "other_levels" for problem in blocking):
                found.append(_problem("no_action", need.channel, need.level))
            continue
        on = minutes_on([t for t in sheet.timed_actions if t.channel is need.channel])
        problem = _problem("daily_hours", need.channel, None)
        found.append({**problem, "hours": on / 60, "wanted": need.quoted})
    return found


NOT_A_NUMBER = "which is not a number, so nothing can show whether the sheet applies it"
NOT_WHOLE = (
    "which is not a whole number, so the device cannot be set to it (a sheet that sets the whole"
    " number just below it is let through with this note)"
)


def _problem_texts(problems: list[Problem]) -> list[str]:
    """The English wording; other levels of one channel read as one list, as before."""
    texts: list[str] = []
    others: dict[object, list[object]] = {}
    for problem in problems:
        channel, level = problem["channel"], problem["level"]
        if isinstance(level, str):
            texts.append(f"{channel} should be at {level}, {NOT_A_NUMBER}")
        elif isinstance(problem.get("wanted"), str):
            texts.append(f"{channel} should be on {problem['wanted']} h a day, {NOT_A_NUMBER}")
        elif problem["kind"] == "not_host":
            texts.append(f"{channel} is not host-controlled")
        elif problem["kind"] == "no_action":
            why = f", {NOT_WHOLE}" if isinstance(level, float) else ""
            texts.append(f"no timed action sets {channel} to {level}{why}")
        elif problem["kind"] == "daily_hours":
            texts.append(
                f"{channel} is on {problem['hours']:g} h a day, not {problem['wanted']:g} h"
            )
        else:
            others.setdefault(channel, []).append(problem["other"])
    texts += [f"timed actions also set {channel} to {levels}" for channel, levels in others.items()]
    return texts


def _describe(treatment: Treatment, catalog: Catalog | None = None) -> str:
    fixed = ", ".join(f"{n.factor} {_shown(n)}" for n in requirements(treatment, catalog))
    return f"{treatment.id} ({fixed})"


def _shown(need: Requirement) -> str:
    if need.measure == "level":
        return str(need.level)
    return f"{need.value:g} h/d" if need.comparable else need.quoted


def check_treatment(
    sheet: RunSheet,
    protocol: ResearchProtocol,
    round_number: int | None,
    catalog: Catalog | None = None,
) -> tuple[Finding, ...]:
    """Blocking when the sheet does not apply the round's treatment, or, when the round has no
    single allocation, none of the protocol's treatments. Nothing to check (no treatment fixes a
    level, or the round's own treatment fixes none): no finding.

    A value the device cannot be set to (a text, or a level such as 70.5) is always a finding.
    Alone, with the sheet at the whole level below a fractional one, it only informs: new
    protocols cannot hold one, and a stage already running under an old protocol must stay
    renewable, which a blocking finding would prevent."""
    checkable = [t for t in protocol.treatments if requirements(t, catalog)]
    if not checkable:
        return ()
    expected = allocated(protocol, round_number)
    if expected is not None and not requirements(expected, catalog):
        return ()
    if expected is not None:
        failed = applies(sheet, expected, catalog)
        problems = failed + _unsettable(sheet, expected, catalog)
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
        return (finding if failed else _informing(finding),)
    met = [t for t in checkable if not applies(sheet, t, catalog)]  # nothing holds the sheet up
    if any(not _unsettable(sheet, t, catalog) for t in met):
        return ()
    numbered = [t for t in checkable if any(n.comparable for n in requirements(t, catalog))]
    failed = bool(numbered) and not any(t in met for t in numbered)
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
    return (none if failed else _informing(none),)


def _informing(finding: Finding) -> Finding:
    return finding.model_copy(update={"blocking": False})


# --- what the device recorded ------------------------------------------------------------------

# the reading block of each level channel in a device sample (as ``control/device.MODULES``);
# the pump is an outlet that is only on or off, so a level factor cannot be read back for it
DEVICE_FIELDS = {Channel.LIGHT: "light", Channel.EXHAUST: "blower", Channel.FAN: "fan"}
MAX_OTHER_SHARE = 0.1  # readings at another non-zero level, beyond which the treatment slipped


def _recorded(data: dict, channel: Channel, light_outlet: int | None = None) -> int | float | None:
    """The level a sample recorded, never cut to a whole one; a light whose switched outlet
    ``light_outlet`` is off is off (0), and one whose outlet the sample does not show is not
    recorded, nor is a level that is not a finite number."""
    block = data.get(DEVICE_FIELDS[channel])
    level = block.get("level") if isinstance(block, dict) else None
    if not isinstance(level, int | float) or isinstance(level, bool):
        return None
    if isinstance(level, float) and not math.isfinite(level):
        return None
    if channel is Channel.LIGHT:
        powered = light_powered(data, light_outlet)
        if powered is None:
            return None
        if not powered:
            return OFF
    return int(level) if level == int(level) else level


def _level_requirements(
    treatment: Treatment, catalog: Catalog | None
) -> list[tuple[Channel, int | float | str, bool]]:
    """The (channel, level, readable) triples a treatment fixes; a fractional level stays as it
    is and one that is no number is its quoted text, so no whole reading equals either.
    Without a catalog these are the treatment's channel-named keys that the device reads back;
    with one, a factor the catalog applies through a channel too, and such a factor on a channel
    the device cannot read is listed as not readable rather than dropped."""
    return [
        (r.channel, r.level, r.channel in DEVICE_FIELDS)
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
    is complete (see ``unread_hours``). No day shows hours that are no number."""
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
            if not req.comparable or abs(hours - req.value) * 60 > DELIVERED_TOLERANCE_MINUTES
        ]
        if off:
            problems.append(
                {
                    "channel": req.channel.value,
                    "kind": "daily_hours",
                    "hours": req.value if req.comparable else req.quoted,
                    "days": off,
                }
            )
    return problems
