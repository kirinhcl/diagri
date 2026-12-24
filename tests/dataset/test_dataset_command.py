import hashlib
import json
import sqlite3
import sys

import pytest
from dataset_support import (
    CURRENT_CATALOG,
    EXPERIMENT,
    HELD_RECORD_IDS,
    OPERATOR_NAMES,
    OUTCOME,
    PROTOCOL,
    STAGE,
    WINDOW,
    build_fixture,
    read_rows,
)

from growbridge.archive import snapshot as snap
from growbridge.archive.db import Database
from growbridge.archive.models import ActionState
from growbridge.archive.store import Archive
from growbridge.cli import main
from growbridge.control.action_archive import ActionArchive
from growbridge.control.ledger import Ledger
from growbridge.dataset import command
from growbridge.dataset.build import COUNT_NAMES
from growbridge.dataset.command import export_dataset
from growbridge.dataset.pseudonym import Pseudonymizer
from growbridge.dataset.schema import TABLES
from growbridge.dataset.source import ExportRefused
from growbridge.ports import Actor
from growbridge.research.holdout import HoldoutRegistry
from growbridge.sim.clock import START, FakeClock
from growbridge.sim.control import FakeControl
from growbridge.sim.fixtures import make_run_sheet
from growbridge.workflow.service import WorkflowService
from growbridge.workflow.states import StageState

WAL_FILES = {".sqlite3-wal", ".sqlite3-shm"}
ARGS = ("CC-BY-4.0", "Lab", None, "0.0.0-test")


class World:
    def __init__(self, data_dir, snapshot_id, service, operator):
        self.data_dir = data_dir
        self.snapshot_id = snapshot_id
        self.service = service
        self.operator = operator
        self.project_id = service.store.projects_of_experiment(EXPERIMENT)[0]


@pytest.fixture
def world(tmp_path, monkeypatch, request):
    """A daemon-shaped data directory: archive, workflow and agents databases, one frozen round.

    Its name is ``data`` unless a test parametrizes ``world`` indirectly with another name."""
    monkeypatch.setattr(command, "packaged_catalog", lambda: CURRENT_CATALOG)
    data_dir = tmp_path / getattr(request, "param", "data")
    data_dir.mkdir()
    clock = FakeClock()
    archive_db = Database(data_dir / "archive.sqlite3")
    workflow_db = Database(data_dir / "workflow.sqlite3")
    agents_db = Database(data_dir / "agents.sqlite3")
    archive = Archive(archive_db, data_dir / "archive", clock)
    inputs = build_fixture(archive, clock, monkeypatch)
    service = WorkflowService(
        workflow_db, clock, FakeControl(clock), check_treatments=False, catalog=CURRENT_CATALOG
    )
    operator = Actor(kind="operator", id="op-1", reauth_at=clock.now())
    project_id = service.create_project("lettuce light series", operator)
    protocol = PROTOCOL.model_copy(update={"project_id": project_id})
    service.save_protocol(protocol, operator)
    round_id = service.create_round(project_id, protocol.id, operator)
    sheet = make_run_sheet(
        id="sheet-1", project_id=project_id, experiment_id=EXPERIMENT, stage_id=STAGE
    )
    service.submit_run_sheet(round_id, sheet, operator)
    registry = HoldoutRegistry(agents_db, clock, None, CURRENT_CATALOG)
    development = ["batch-1", "batch-2"]
    registry.register(project_id, "holdout-before", ["batch-h1"], [OUTCOME], development)
    registry.register(project_id, "holdout-after", ["batch-h2"], [OUTCOME], development)
    found = World(data_dir, inputs.data.snapshot.id, service, operator)
    found.archive, found.clock = archive, clock
    yield found
    for db in (archive_db, workflow_db, agents_db):
        db.close()


def dumps(data_dir):
    """Logical content of the databases and the hash of every other file (not -wal/-shm)."""
    state = {}
    for path in sorted(data_dir.rglob("*")):
        if path.suffix == ".sqlite3":
            connection = sqlite3.connect(path)
            try:
                state[path.name] = list(connection.iterdump())
            finally:
                connection.close()
        elif path.is_file() and path.name != "pseudonym.key" and path.suffix not in WAL_FILES:
            state[str(path.relative_to(data_dir))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return state


def run(world, out, *args):
    return export_dataset(world.data_dir, world.snapshot_id, out, *(args or ARGS))


def test_export_writes_the_dataset(world, tmp_path):
    summary = run(world, tmp_path / "out")
    names = sorted(p.name for p in (tmp_path / "out").iterdir())
    assert names == sorted([t.file for t in TABLES] + ["croissant.json"])
    assert summary.rows["measurements.csv"] >= 1
    assert set(summary.counts) == set(COUNT_NAMES)
    assert summary.out == tmp_path / "out"


def test_export_applies_the_registered_holdouts(world, tmp_path):
    summary = run(world, tmp_path / "out")
    assert summary.rows["withheld.csv"] >= 1


def rows_of(out, name):
    return read_rows((out / name).read_bytes())


def test_export_withholds_outcomes_held_out_after_the_freeze(world, tmp_path):
    """``m-held-after`` is in the snapshot: its holdout was registered in agents.sqlite3 after
    the freeze, and only the export-time filter keeps it out (spec §9)."""
    summary = run(world, tmp_path / "out")
    ids = {row["record_id"] for row in rows_of(tmp_path / "out", "measurements.csv")}
    assert ids and not ids & set(HELD_RECORD_IDS)
    assert summary.counts["withheld_at_export"] == 1


def test_export_reports_records_corrected_after_the_freeze(world, tmp_path):
    summary = run(world, tmp_path / "out")
    assert summary.counts["corrected_after_freeze"] == 1
    metadata = json.loads((tmp_path / "out" / "croissant.json").read_text(encoding="utf-8"))
    values = {p["name"]: p["value"] for p in metadata["additionalProperty"]}
    assert values["corrected_after_freeze_ids"] == "m-tent-2"


ROW_IDS = {"measurements.csv": "record_id", "actions.csv": "request_id", "interventions.csv": "id"}


def operators(out):
    """(file, row id) to the exported operator pseudonym, for every row that names one."""
    return {
        (name, row[id_column]): row["operator"]
        for name, id_column in ROW_IDS.items()
        for row in rows_of(out, name)
        if row["operator"]
    }


def test_one_person_keeps_one_pseudonym_across_snapshots(world, tmp_path):
    second = snap.freeze(
        world.archive,
        EXPERIMENT,
        world.clock,
        START,
        START + WINDOW,
        60,
        90,
        declared=PROTOCOL.variables,
        catalog=CURRENT_CATALOG,
    )
    assert second.id != world.snapshot_id
    run(world, tmp_path / "first")
    export_dataset(world.data_dir, second.id, tmp_path / "second", *ARGS)
    first, later = operators(tmp_path / "first"), operators(tmp_path / "second")
    key = (world.data_dir / "export" / "pseudonym.key").read_bytes()
    named = {Pseudonymizer(key)(name) for name in OPERATOR_NAMES}
    assert set(first.values()) == set(later.values()) == named and len(named) == 3
    shared = first.keys() & later.keys()
    assert ("measurements.csv", "m-bench") in shared
    assert all(first[row] == later[row] for row in shared)
    # Bo Chen recorded m-tent-2 and, after the first freeze, its correction
    tent = first[("measurements.csv", "m-tent-2")]
    assert later[("measurements.csv", "m-tent-2-late-fix")] == tent


def test_each_request_is_one_row_with_its_state_at_the_freeze(world, tmp_path):
    """Archive to CSV: the archive keeps a record per state change, the table a row per request."""
    from dataset_support import _action

    def freeze():
        return snap.freeze(
            world.archive,
            EXPERIMENT,
            world.clock,
            START,
            START + WINDOW,
            60,
            90,
            declared=PROTOCOL.variables,
            catalog=CURRENT_CATALOG,
        )

    def exported(snapshot_id, name):
        summary = export_dataset(world.data_dir, snapshot_id, tmp_path / name, *ARGS)
        rows = rows_of(tmp_path / name, "actions.csv")
        assert summary.rows["actions.csv"] == len(rows) == len({r["request_id"] for r in rows})
        assert [r["created_at"] for r in rows] == sorted(r["created_at"] for r in rows)
        return {r["request_id"]: r for r in rows}

    # created inside the window, sent and confirmed after its end
    unsent = {"sent_at": None, "confirmed_at": None, "confirmed_level": None}
    created = _action("req-late", WINDOW - 1, "manual", state=ActionState.PENDING, **unsent)
    sending = {"state": ActionState.MAYBE_SENT, "sent_at": START + WINDOW + 5}
    sent = created.model_copy(update=sending)
    done = {
        "state": ActionState.CONFIRMED,
        "confirmed_at": START + WINDOW + 6,
        "confirmed_level": 40,
    }
    world.archive.append_action(created)
    world.archive.append_action(sent)
    early = freeze()
    world.archive.append_action(sent.model_copy(update=done))
    late = freeze()

    before, after = exported(early.id, "early"), exported(late.id, "late")
    assert before["req-late"]["state"] == "maybe_sent"
    assert before["req-late"]["sent_at"] and not before["req-late"]["confirmed_at"]
    assert after["req-late"]["state"] == "confirmed"
    assert after["req-late"]["confirmed_level"] == "40"
    assert before.keys() == after.keys()


def test_a_watering_stays_in_the_table_when_its_request_id_is_used_again(world, tmp_path):
    """From the control ledger to the CSV. The ledger is restored to before the watering, its
    request id is used again, and that second action is closed as never sent; then the ledger is
    restored once more, to when the watering was on its way."""
    from dataset_support import _action

    pump = {"channel": "pump", "planned_level": 1}
    watered = _action(
        "req-twice", 100, "manual", **pump, confirmed_level=1, ran_seconds=4.2, operator="Bo Chen"
    )
    on_its_way = watered.model_copy(
        update={"state": ActionState.MAYBE_SENT, "ran_seconds": None, "confirmed_level": None}
    )
    second = _action(
        "req-twice",
        WINDOW - 5,
        "manual",
        **pump,
        state=ActionState.VOID,
        sent_at=None,
        confirmed_at=None,
        confirmed_level=None,
        error_code="void_restart",
    )
    lost = on_its_way.model_copy(
        update={"state": ActionState.UNKNOWN, "error_code": "lost_receipt"}
    )
    for record in (on_its_way, watered):
        world.archive.append_action(record)
    for number, restored in enumerate((second, lost)):
        ledger = Ledger(Database(tmp_path / f"control-{number}.db"))
        ledger.insert_action(restored, "print")
        copy = ActionArchive(ledger, world.archive, world.clock)
        while copy.step():
            pass
        ledger.db.close()
    shot = snap.freeze(
        world.archive,
        EXPERIMENT,
        world.clock,
        START,
        START + WINDOW,
        60,
        90,
        declared=PROTOCOL.variables,
        catalog=CURRENT_CATALOG,
    )

    export_dataset(world.data_dir, shot.id, tmp_path / "out", *ARGS)

    rows = [r for r in rows_of(tmp_path / "out", "actions.csv") if r["request_id"] == "req-twice"]
    assert [(r["state"], r["ran_seconds"]) for r in rows] == [("confirmed", "4.2"), ("void", "")]
    frozen = world.archive.root / "snapshots" / shot.id / "actions.jsonl"
    lines = frozen.read_text(encoding="utf-8")
    assert lines.count('"req-twice"') == 3  # every state that was archived, and no other


def exported_files(world, out, snapshot_id=None):
    export_dataset(world.data_dir, snapshot_id or world.snapshot_id, out, *ARGS)
    return {path.name: path.read_bytes() for path in out.iterdir()}


def stage_cells(files):
    return [tuple(row.values()) for row in read_rows(files["stages.csv"])]


def started(world, stage_id, at, state=StageState.STOPPED):
    store = world.service.store
    store.update_stage(store.stage(stage_id), started_at=at, state=state)


def next_sheet(world, stage_id):
    """Another run sheet of the same experiment, filed in its round."""
    (round_id,) = world.service.store.round_ids_of_experiment(EXPERIMENT)
    sheet = make_run_sheet(
        id=f"sheet-{stage_id}",
        project_id=world.project_id,
        experiment_id=EXPERIMENT,
        stage_id=stage_id,
    )
    world.service.submit_run_sheet(round_id, sheet, world.operator)


def test_a_redone_stage_has_its_own_id_and_the_same_place(world, tmp_path):
    from dataset_support import _sample

    started(world, STAGE, START)
    next_sheet(world, "again")
    begun = 2 * WINDOW
    started(world, "again", START + begun)
    for number in range(3):
        at = begun + 60 * number
        sample = _sample(f"s-again-{number}", at, {"temp": 24.0 + number}, stage_id="again")
        world.archive.append_sample(sample)
    window = (START + begun, START + begun + 120)
    second = snap.freeze(
        world.archive,
        EXPERIMENT,
        world.clock,
        *window,
        60,
        90,
        declared=PROTOCOL.variables,
        catalog=CURRENT_CATALOG,
    )

    first = stage_cells(exported_files(world, tmp_path / "first"))
    again = stage_cells(exported_files(world, tmp_path / "second", second.id))

    assert first == [(STAGE, "1", "vegetative", "true")]
    assert again == [("again", "1", "vegetative", "true")]


def test_names_come_from_the_protocol_version_the_round_ran_under(world, tmp_path):
    before = exported_files(world, tmp_path / "before")
    renamed = PROTOCOL.model_copy(
        update={
            "project_id": world.project_id,
            "version": PROTOCOL.version + 1,
            "stages": ("seedling", "vegetative growth"),
        }
    )
    world.service.save_protocol(renamed, world.operator)
    assert world.service.store.latest_protocol(PROTOCOL.id, world.project_id) == renamed

    after = exported_files(world, tmp_path / "after")

    assert [cells[:3] for cells in stage_cells(after)] == [(STAGE, "1", "vegetative")]
    assert after == before


def test_a_place_that_was_not_recorded_stays_empty(world, tmp_path):
    before = exported_files(world, tmp_path / "before")
    world.service.db.execute("UPDATE wf_stages SET protocol_stage = NULL")

    after = exported_files(world, tmp_path / "after")

    assert stage_cells(after) == [(STAGE, "", "", "")]
    changed = {name for name in before if before[name] != after[name]}
    assert changed == {"stages.csv", "croissant.json"}


def test_a_later_run_sheet_does_not_change_the_export_of_a_snapshot(world, tmp_path):
    started(world, STAGE, START)
    before = exported_files(world, tmp_path / "before")
    next_sheet(world, "later")
    started(world, "later", START + 2 * WINDOW, StageState.RUNNING)

    assert exported_files(world, tmp_path / "after") == before


@pytest.mark.parametrize(
    ("starts", "marked"),
    [
        ((START,), "true"),
        ((START + 0.001,), ""),  # the nearest start is not taken
        ((None,), ""),
        ((START, START + 1), "true"),
        ((START, START), ""),
    ],
    ids=["equal", "near", "not_started", "one_of_two", "both"],
)
def test_the_snapshot_stage_is_the_only_one_that_started_with_the_window(
    world, tmp_path, starts, marked
):
    started(world, STAGE, starts[0])
    if len(starts) == 2:
        next_sheet(world, "other")
        started(world, "other", starts[1])
    cells = stage_cells(exported_files(world, tmp_path / "out"))
    assert cells == [(STAGE, "1", "vegetative", marked)]


def test_a_snapshot_whose_rows_name_no_stage_still_lists_its_own(world, tmp_path):
    """The window alone says which stage was frozen; other stages of the round are not listed."""
    started(world, STAGE, START + 3 * WINDOW)
    empty = snap.freeze(
        world.archive,
        EXPERIMENT,
        world.clock,
        START + 3 * WINDOW,
        START + 4 * WINDOW,
        60,
        90,
        declared=PROTOCOL.variables,
        catalog=CURRENT_CATALOG,
    )
    files = exported_files(world, tmp_path / "out", empty.id)
    assert read_rows(files["sensor_readings.csv"]) == []
    assert stage_cells(files) == [(STAGE, "1", "vegetative", "true")]


def test_a_holdout_does_not_show_in_the_stages(world, tmp_path):
    before = exported_files(world, tmp_path / "before")
    agents_db = Database(world.data_dir / "agents.sqlite3")
    try:
        registry = HoldoutRegistry(agents_db, world.clock, None, CURRENT_CATALOG)
        held = ["batch-2"]
        registry.register(world.project_id, "holdout-new", held, [OUTCOME], ["batch-1", "batch-3"])
    finally:
        agents_db.close()

    after = exported_files(world, tmp_path / "after")

    assert after["measurements.csv"] != before["measurements.csv"]
    assert after["stages.csv"] == before["stages.csv"]
    for text in ("batch-h1", "batch-h2", "batch-2", *HELD_RECORD_IDS):
        assert text.encode() not in after["stages.csv"]


def test_export_writes_nothing_but_the_key(world, tmp_path):
    before = dumps(world.data_dir)
    run(world, tmp_path / "out")
    assert dumps(world.data_dir) == before
    assert (world.data_dir / "export" / "pseudonym.key").exists()


@pytest.mark.parametrize("where", ["exists", "inside_data_dir", "missing_parent"])
def test_bad_out_is_refused(world, tmp_path, where):
    inside = world.data_dir / "out"
    out = {"exists": tmp_path, "inside_data_dir": inside, "missing_parent": tmp_path / "no" / "out"}
    with pytest.raises(ExportRefused):
        run(world, out[where])
    assert not inside.exists() and not (tmp_path / "no").exists()


def test_experiment_in_two_rounds_is_refused(world, tmp_path):
    """The workflow refuses the second round's sheet now, but rows stored before that rule remain:
    stage 2 is submitted under another experiment, then given the first one in the database."""
    service, operator = world.service, world.operator
    second = service.create_round(world.project_id, PROTOCOL.id, operator)
    sheet = make_run_sheet(
        id="sheet-2",
        project_id=world.project_id,
        experiment_id="experiment-other",
        stage_id="stage-2",
    )
    service.submit_run_sheet(second, sheet, operator)
    service.db.execute(
        "UPDATE wf_stages SET experiment_id = ? WHERE stage_id = 'stage-2'", (EXPERIMENT,)
    )
    with pytest.raises(ExportRefused, match="round"):
        run(world, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_failed_write_leaves_nothing_behind(world, tmp_path, monkeypatch):
    calls = []
    original = command.Path.write_bytes

    def failing(self, content):
        calls.append(self.name)
        if len(calls) == 2:
            raise OSError("disk full")
        return original(self, content)

    monkeypatch.setattr(command.Path, "write_bytes", failing)
    with pytest.raises(OSError, match="disk full"):
        run(world, tmp_path / "out")
    assert len(calls) == 2
    assert not (tmp_path / "out").exists()
    assert not any(p.name.startswith(".out.partial") for p in tmp_path.iterdir())


@pytest.mark.parametrize("name", ["archive", "workflow", "agents"])
def test_missing_database_is_refused_and_not_created(world, tmp_path, name):
    (world.data_dir / f"{name}.sqlite3").unlink()
    with pytest.raises(ExportRefused, match=f"{name}.sqlite3"):
        run(world, tmp_path / "out")
    assert not (world.data_dir / f"{name}.sqlite3").exists()


NAMESPACE_OF = {"archive": "archive", "workflow": "workflow", "agents": "research_holdout"}


def lag(data_dir, name):
    """Make one database one schema step older than the code, in the namespace the export reads."""
    connection = sqlite3.connect(data_dir / f"{name}.sqlite3")
    try:
        connection.execute(
            "DELETE FROM schema_steps WHERE namespace = ? AND step = "
            "(SELECT MAX(step) FROM schema_steps WHERE namespace = ?)",
            (NAMESPACE_OF[name], NAMESPACE_OF[name]),
        )
        connection.commit()
    finally:
        connection.close()


@pytest.mark.parametrize("name", ["archive", "workflow", "agents"])
def test_database_older_than_the_code_is_refused_unchanged(world, tmp_path, name):
    lag(world.data_dir, name)
    before = dumps(world.data_dir)
    with pytest.raises(ExportRefused, match=f"{name}.sqlite3 is older"):
        run(world, tmp_path / "out")
    assert dumps(world.data_dir) == before
    assert not (world.data_dir / "export").exists()
    assert not (tmp_path / "out").exists()


def test_unmigrated_database_is_refused_unchanged(world, tmp_path):
    path = world.data_dir / "agents.sqlite3"
    path.rename(tmp_path / "moved.sqlite3")
    sqlite3.connect(path).close()
    before = dumps(world.data_dir)
    with pytest.raises(ExportRefused, match="older"):
        run(world, tmp_path / "out")
    assert dumps(world.data_dir) == before


def test_a_wal_database_without_schema_steps_is_refused_as_old(world, tmp_path):
    path = world.data_dir / "agents.sqlite3"
    for suffix in WAL_FILES:
        path.with_suffix(suffix).replace(tmp_path / f"moved{suffix}")
    path.replace(tmp_path / "moved.sqlite3")
    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA journal_mode=WAL")
    finally:
        connection.close()
    with pytest.raises(ExportRefused, match="no schema recorded"):
        run(world, tmp_path / "out")


def test_busy_database_is_refused(world, tmp_path, monkeypatch):
    def busy(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(command, "_lag", busy)
    with pytest.raises(ExportRefused, match="busy"):
        run(world, tmp_path / "out")


@pytest.mark.parametrize("world", ["a#b", "c%41d", "e?f#g%2"], indirect=True)
def test_a_data_directory_name_is_not_read_as_uri_syntax(world, tmp_path):
    """``#``, ``?`` and ``%`` in the path must not cut or decode the read-only URI: a cut URI
    loses ``mode=ro`` and opens (creating) another file read-write."""
    before = dumps(world.data_dir)
    summary = run(world, tmp_path / "out")
    assert summary.rows["measurements.csv"] >= 1
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([world.data_dir.name, "out"])
    assert dumps(world.data_dir) == before


def raising(error):
    def fail(*args, **kwargs):
        raise error

    return fail


def busy_snapshot_error():
    """A lock error as SQLite raises it: the extended code SQLITE_BUSY_SNAPSHOT, its own text."""
    error = sqlite3.OperationalError("cannot start a read transaction")
    error.sqlite_errorcode = 517
    return error


@pytest.mark.parametrize(
    "error",
    [
        sqlite3.OperationalError("database is locked"),
        sqlite3.OperationalError("database table is locked"),
        busy_snapshot_error(),
    ],
    ids=["locked", "table_locked", "busy_code"],
)
def test_a_lock_while_reading_is_refused_as_busy(world, tmp_path, monkeypatch, error):
    monkeypatch.setattr(command, "read_snapshot", raising(error))
    with pytest.raises(ExportRefused, match="busy"):
        run(world, tmp_path / "out")
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("where", ["_lag", "read_snapshot", "write_dataset"])
@pytest.mark.parametrize(
    "error",
    [
        sqlite3.OperationalError("no such column: added_later"),
        sqlite3.DatabaseError("database disk image is malformed"),
    ],
    ids=["no_such_column", "malformed"],
)
def test_other_sqlite_errors_are_refused_with_sqlite_text(
    world, tmp_path, monkeypatch, where, error
):
    monkeypatch.setattr(command, where, raising(error))
    with pytest.raises(ExportRefused, match=str(error)) as refused:
        run(world, tmp_path / "out")
    assert "busy" not in str(refused.value)
    assert not (tmp_path / "out").exists()


def test_a_file_that_is_not_a_database_is_refused(world, tmp_path):
    path = world.data_dir / "workflow.sqlite3"
    for suffix in WAL_FILES:  # a WAL left beside it would still supply the old pages
        path.with_suffix(suffix).replace(tmp_path / f"moved{suffix}")
    garbage = tmp_path / "garbage"
    garbage.write_bytes(b"not a database, just text " * 200)
    garbage.replace(path)
    with pytest.raises(ExportRefused, match="file is not a database") as refused:
        run(world, tmp_path / "out")
    assert "busy" not in str(refused.value)


def test_unknown_snapshot_is_refused(world, tmp_path):
    with pytest.raises(ExportRefused, match="does not exist"):
        export_dataset(world.data_dir, "snap-missing", tmp_path / "out", *ARGS)


def test_measurement_unit_mismatch_is_refused(world, tmp_path):
    from dataset_support import _measurement

    world.archive.add_measurement(_measurement("m-bad-unit", batch="batch-1", unit="mm"))
    frozen = snap.freeze(
        world.archive,
        EXPERIMENT,
        world.clock,
        START,
        START + WINDOW,
        60,
        90,
        declared=PROTOCOL.variables,
        catalog=CURRENT_CATALOG,
    )
    with pytest.raises(ExportRefused, match="m-bad-unit"):
        export_dataset(world.data_dir, frozen.id, tmp_path / "out", *ARGS)
    assert not (tmp_path / "out").exists()


@pytest.fixture
def main_with(world, tmp_path, monkeypatch):
    config = tmp_path / "config.toml"
    config.write_text(
        f'device = "SIMULATED"\ntoken = "{"t" * 32}"\ndata_dir = "{world.data_dir}"\n'
    )

    def invoke(*args):
        monkeypatch.setattr(sys, "argv", ["growbridge", "--config", str(config), *args])
        main()

    return invoke


def test_cli_reports_a_refusal(main_with, tmp_path, capsys):
    argv = ["--out", str(tmp_path / "out"), "--licence", "CC-BY-4.0", "--creator", "Lab"]
    with pytest.raises(SystemExit) as exit_info:
        main_with("export-dataset", "--snapshot", "snap-missing", *argv)
    assert exit_info.value.code == 1
    assert "export refused" in capsys.readouterr().err


def test_cli_prints_the_summary(main_with, world, tmp_path, capsys):
    main_with(
        "export-dataset",
        "--snapshot",
        world.snapshot_id,
        "--out",
        str(tmp_path / "out"),
        "--licence",
        " CC-BY-4.0 ",
        "--creator",
        "Lab",
        "--url",
        "  ",
    )
    report = json.loads(capsys.readouterr().out)
    assert report["out"] == str(tmp_path / "out")
    assert report["rows"]["measurements.csv"] >= 1
    assert set(report["counts"]) == set(COUNT_NAMES)
    metadata = json.loads((tmp_path / "out" / "croissant.json").read_text(encoding="utf-8"))
    assert metadata["license"] == "CC-BY-4.0"


def test_blank_licence_is_refused(world, tmp_path):
    with pytest.raises(ExportRefused, match="licence"):
        run(world, tmp_path / "out", "  ", "Lab", None, "0.0.0-test")
    assert not (tmp_path / "out").exists()
