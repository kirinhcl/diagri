"""Builders shared by the calibration tests: samples, steps, runs and pump entries."""

from growbridge.archive.models import SampleRecord
from growbridge.calibration.models import (
    NewRun,
    PumpEntry,
    Step,
    StepDone,
    StepPlan,
    StepSample,
)
from growbridge.calibration.settle import LIGHT_LEVELS, WINDOW_SECONDS, summarise

T0 = 1_800_000_000.0
DEVICE = "AC5-1"
HOUSE = "gh-01"
EXHAUST_STEPS = ((0, 100), (100, 100), (100, 75), (100, 50), (100, 25), (0, 100))
PPFD = {0: 0.5, 10: 48.0, 20: 95.0, 40: 190.0, 60: 280.0, 80: 370.0, 100: 450.0}
CLIMATE = {100: (26.0, 50.0), 75: (27.0, 52.0), 50: (28.5, 55.0), 25: (31.0, 60.0)}


def new_run(*parts, **changes):
    parts = parts or ("light", "exhaust")
    fields = {
        "greenhouse_id": HOUSE,
        "device_id": DEVICE,
        "operator": "ana",
        "session_id": "hand-1",
        "parts": parts,
        "capabilities_version": "cap-1",
    }
    if parts == ("pump",):
        fields["pump_seconds"] = (2.5, 5.0)
    else:
        fields |= {"sensor_position": "centre, 40 cm below the lamp", "empty_confirmed": True}
        fields["fan_level"] = 3
    return NewRun(**(fields | changes))


def readings(start, seconds, count, light=0, exhaust=100, **sensors):
    """``count`` evenly spaced samples, the last at the end of the window. Each sensor is a
    function of the sample's number, or a constant."""
    found = []
    for n in range(count):
        at = start + seconds * (n + 1) / count
        values = {k: float(v(n) if callable(v) else v) for k, v in sensors.items()}
        sample_id = f"{DEVICE}:{round(at * 1000)}"
        found.append(StepSample(id=sample_id, at=at, sensors=values, light=light, exhaust=exhaust))
    return tuple(found)


def record(sample, **changes):
    """The archived record a ``StepSample`` is read from."""
    fields = {
        "id": sample.id,
        "experiment_id": None,
        "stage_id": None,
        "device_id": DEVICE,
        "captured_at": None,
        "received_at": sample.at,
        "clock_synced": True,
        "data": {
            "sensor": dict(sample.sensors),
            "light": {"on": int(sample.light > 0), "level": sample.light},
            "blower": {"on": int(sample.exhaust > 0), "level": sample.exhaust},
        },
    }
    return SampleRecord(**(fields | changes))


def light_samples(number, level, ppfd, spread=0.0):
    return readings(
        T0 + 200.0 * number,
        WINDOW_SECONDS["light"],
        6,
        light=level,
        ppfd=lambda n: ppfd + (spread if n % 2 else -spread),
        temp=22.0 + number / 10,
    )


def light_steps(run_id="run", unsettled=(), **changes):
    """The whole light part. ``changes``: ``at_<step number>`` gives that step's PPFD."""
    steps = []
    for number, level in enumerate(LIGHT_LEVELS):
        ppfd = changes.get(f"at_{number}", PPFD[level])
        samples = light_samples(number, level, ppfd, 50.0 if number in unsettled else 0.0)
        steps.append(made(run_id, number, "light", level, 100, samples, T0 + 200.0 * number))
    return tuple(steps)


def exhaust_samples(number, light, exhaust, temp, humi, drift=0.0):
    return readings(
        T0 + 5000.0 + 1000.0 * number,
        WINDOW_SECONDS["exhaust"],
        60,
        light=light,
        exhaust=exhaust,
        temp=lambda n: temp + (drift if n >= 30 else 0.0),
        humi=humi,
    )


def exhaust_steps(run_id="run", references=((22.0, 45.0), (22.0, 45.0)), drifts=None, first=0):
    """The whole exhaust part; ``drifts``: how much warmer a step's second half is."""
    steps = []
    for number, (light, exhaust) in enumerate(EXHAUST_STEPS):
        temp, humi = CLIMATE[exhaust] if light else references[0 if number == 0 else 1]
        drift = (drifts or {}).get(number, 0.0)
        samples = exhaust_samples(number, light, exhaust, temp, humi, drift)
        start = T0 + 5000.0 + 1000.0 * number
        steps.append(made(run_id, first + number, "exhaust", light, exhaust, samples, start))
    return tuple(steps)


def made(run_id, number, part, light, exhaust, samples, start):
    plan = StepPlan(
        run_id=run_id,
        step=number,
        part=part,
        light=light,
        exhaust=exhaust,
        request_ids=(f"{run_id}:{number}",),
        planned_at=start - 60,
    )
    summary = summarise(part, samples, start, start + WINDOW_SECONDS[part])
    done = StepDone(run_id=run_id, step=number, confirmed_at=start - 59, summary=summary)
    return Step(plan=plan, done=done)


def pump_entry(number, seconds, ml, run_id="run", **changes):
    fields = {
        "entry_id": f"entry-{number}",
        "run_id": run_id,
        "request_id": f"pump-{number}",
        "seconds": seconds,
        "ran_seconds": seconds,
        "ml": ml,
        "operator": "ana",
        "at": T0 + 100.0 * number,
    }
    return PumpEntry(**(fields | changes))


def pump_series(run_id="run"):
    amounts = [(2.5, 20.0), (2.5, 22.0), (2.5, 21.0), (5.0, 45.0), (5.0, 47.0), (5.0, 46.0)]
    return tuple(pump_entry(n, seconds, ml, run_id) for n, (seconds, ml) in enumerate(amounts))


def store_steps(store, steps):
    for step in steps:
        store.plan_step(step.plan)
        store.finish_step(step.done)
