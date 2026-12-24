"""Round and project zips: their layout, what is left out and why, and when nothing is exported."""

import csv
import hashlib
import io
import json
import zipfile

import pytest
from export_support import (
    analysed,
    frozen_round,
    full_round,
    measurement,
    publish,
    snapshot_of,
    started,
)
from test_export_readiness import seed_stages

from growbridge.dataset.build import dataset_tables
from growbridge.dataset.command import assemble_inputs
from growbridge.dataset.pseudonym import Pseudonymizer
from growbridge.dataset.schema import TABLES
from growbridge.export import bundle
from growbridge.export.service import ExportService, ExportSources, slug
from growbridge.ports import Denied
from growbridge.sim.clock import START
from growbridge.sim.fixtures import make_protocol
from growbridge.workflow.states import StageState

KEY = b"k" * 32


def service(bench, max_bytes=1_000_000_000, max_run_output_bytes=200_000_000) -> ExportService:
    sources = ExportSources(
        workflow=bench.workflow,
        archive=bench.archive,
        runner=bench.runner,
        holdout=bench.holdout,
        pseudonym=Pseudonymizer(KEY),
        software_version="test",
        max_run_output_bytes=max_run_output_bytes,
    )
    return ExportService(sources, max_bytes)


def opened(result) -> zipfile.ZipFile:
    return zipfile.ZipFile(result.file)


def readme(names_zip: zipfile.ZipFile, prefix: str = "") -> str:
    return names_zip.read(prefix + "README.md").decode("utf-8")


def test_round_zip_layout(bench):
    round_id, snap, _, _, run = full_round(bench)
    result = service(bench).round_zip(round_id, "en")
    assert result.filename == "diagri-lettuce-light-series-round-1.zip"
    names = opened(result).namelist()
    stage = f"stage-1-{snap.id.removeprefix('snap_')[:8]}"
    for name in ("README.md", "report/report.md", "report/report.json", "protocol.json"):
        assert name in names
    for t in TABLES:
        assert f"data/{stage}/{t.file}" in names
        assert f"spreadsheet/{stage}/{t.file}" in names
    assert f"data/{stage}/croissant.json" in names
    for name in ("run.json", "script.py", "stdout.txt", "stderr.txt", "outputs/result.csv"):
        assert f"analysis/{run.id}/{name}" in names
    assert not [n for n in names if n.endswith((".jsonl", "manifest.json"))]
    result.file.seek(0)
    assert result.size == len(result.file.read())


def test_report_json_digest_matches_archive(bench):
    round_id, _, artifact, _, _ = full_round(bench)
    data = opened(service(bench).round_zip(round_id, "en")).read("report/report.json")
    assert hashlib.sha256(data).hexdigest() == artifact.sha256


def test_data_tables_equal_cli_tables(bench, tmp_path):
    round_id, snap, _, _, _ = full_round(bench)
    zipped = opened(service(bench).round_zip(round_id, "en"))
    inputs = assemble_inputs(
        bench.archive,
        bench.workflow.store,
        bench.holdout,
        Pseudonymizer(KEY),
        snap.id,
        licence="x",
        creator="y",
        url=None,
        software_version="test",
        catalog=bench.workflow.catalog,
    )
    stage = f"stage-1-{snap.id.removeprefix('snap_')[:8]}"
    (tmp_path / "tables").mkdir()
    for name, path in dataset_tables(inputs, tmp_path / "tables").tables.items():
        assert zipped.read(f"data/{stage}/{name}") == path.read_bytes(), name


def test_each_spreadsheet_file_is_the_copy_of_its_own_table(bench, tmp_path):
    round_id, snap, _, _, _ = full_round(bench)
    zipped = opened(service(bench).round_zip(round_id, "en"))
    stage = f"stage-1-{snap.id.removeprefix('snap_')[:8]}"
    for t in TABLES:
        source, target = tmp_path / f"data-{t.file}", tmp_path / f"copy-{t.file}"
        source.write_bytes(zipped.read(f"data/{stage}/{t.file}"))
        bundle.spreadsheet_copy(t.file, source, target)
        assert zipped.read(f"spreadsheet/{stage}/{t.file}") == target.read_bytes(), t.file


def test_changed_report_file_is_left_out_with_a_note(bench):
    round_id, _, _, path, _ = full_round(bench)
    path.write_text('{"conclusion": "supported"}', encoding="utf-8")
    zipped = opened(service(bench).round_zip(round_id, "en"))
    assert not [n for n in zipped.namelist() if n.startswith("report/")]
    assert "no longer matches the digest" in readme(zipped)


def test_unpublished_report_and_no_run(bench):
    round_id, _ = frozen_round(bench)
    zipped = opened(service(bench).round_zip(round_id, "en"))
    names = zipped.namelist()
    assert not [n for n in names if n.startswith(("report/", "analysis/"))]
    text = readme(zipped)
    assert "No report has been published" in text
    assert "No analysis run was recorded" in text


def test_old_run_without_stdout_notes_it(bench):
    round_id, _, _, _, run = full_round(bench)
    (bench.tmp_path / "analysis" / run.id / "stdout.txt").unlink()
    zipped = opened(service(bench).round_zip(round_id, "en"))
    assert f"analysis/{run.id}/stdout.txt" not in zipped.namelist()
    assert f"Run {run.id} ran before DiAGRI kept the full printed output" in readme(zipped)


def test_outputs_over_limit_are_left_out(bench):
    round_id, snap = frozen_round(bench)
    run = analysed(bench, snap, {"big.bin": b"x" * 11})
    zipped = opened(service(bench, max_run_output_bytes=10).round_zip(round_id, "en"))
    assert f"analysis/{run.id}/outputs/big.bin" not in zipped.namelist()
    assert f"analysis/{run.id}/run.json" in zipped.namelist()
    assert f"The output files of run {run.id} are larger than" in readme(zipped)


def test_an_output_symlink_is_never_followed(bench):
    round_id, snap = frozen_round(bench)
    run = analysed(bench, snap, {})
    secret = bench.tmp_path / "secret.txt"
    secret.write_text("private")
    (bench.tmp_path / "analysis" / run.id / "out" / "link.txt").symlink_to(secret)
    zipped = opened(service(bench).round_zip(round_id, "en"))
    assert f"analysis/{run.id}/outputs/link.txt" not in zipped.namelist()


def test_missing_taxon_skips_croissant_only(bench, monkeypatch):
    round_id, snap = frozen_round(bench)
    monkeypatch.setattr(bundle, "croissant_problems", lambda inputs: ("crop_taxon is empty",))
    zipped = opened(service(bench).round_zip(round_id, "en"))
    stage = f"stage-1-{snap.id.removeprefix('snap_')[:8]}"
    assert f"data/{stage}/croissant.json" not in zipped.namelist()
    assert f"data/{stage}/measurements.csv" in zipped.namelist()
    assert "crop_taxon is empty" in readme(zipped)


def test_croissant_names_the_project_and_an_internal_licence(bench):
    round_id, snap = frozen_round(bench)
    zipped = opened(service(bench).round_zip(round_id, "en"))
    stage = f"stage-1-{snap.id.removeprefix('snap_')[:8]}"
    meta = json.loads(zipped.read(f"data/{stage}/croissant.json"))
    assert "Not released: internal export from DiAGRI" in json.dumps(meta)
    assert "lettuce light series" in json.dumps(meta, ensure_ascii=False)


def test_holdout_conflict_refuses_round(bench):
    round_id, _ = frozen_round(bench)
    bench.db.execute(
        "INSERT INTO holdouts(holdout_id, project_id, batch_ids, outcome_fields, registered_at, "
        "development_batches) VALUES (?, ?, ?, ?, ?, ?)",
        ("h1", bench.project_id, '["b1"]', '["canopy_area_growth"]', START, '["b2", "b3"]'),
    )
    with pytest.raises(Denied) as caught:
        service(bench).round_zip(round_id, "en")
    assert caught.value.reason == "export_holdout_conflict"


def test_project_zip_skips_unready_rounds(bench):
    first, _ = frozen_round(bench)
    second = bench.workflow.create_round(bench.project_id, "protocol-1", bench.designer)
    result = service(bench).project_zip(bench.project_id, "en", "alice")
    assert result.filename == "diagri-lettuce-light-series.zip"
    zipped = opened(result)
    names = zipped.namelist()
    assert "round-1/README.md" in names
    assert not [n for n in names if n.startswith("round-2/")]
    text = readme(zipped)
    assert "round-1/" in text
    assert "Round 2" in text and "no frozen data snapshot" in text
    assert "alice" not in text and "op-" in text
    assert second


def test_project_with_no_ready_round_is_refused(bench):
    bench.seed_round()
    with pytest.raises(Denied) as caught:
        service(bench).project_zip(bench.project_id, "en", "alice")
    assert caught.value.reason == "export_project_not_ready"


def test_project_over_limit_is_refused(bench):
    frozen_round(bench)
    with pytest.raises(Denied) as caught:
        service(bench, max_bytes=1_000).project_zip(bench.project_id, "en", "alice")
    assert caught.value.reason == "export_too_large"
    assert caught.value.params == {"limit_bytes": 1_000}


def test_filename_slug():
    assert slug("Tomato VPD / Ärjy", "project_0123456789") == "tomato-vpd-rjy"
    assert slug("x" * 60, "project_0123456789") == "x" * 40


def test_filename_falls_back_to_id_for_non_ascii_name(bench):
    bench.seed_round()
    bench.workflow.store.db.execute(
        "UPDATE wf_projects SET name = ? WHERE id = ?", ("番茄试验", bench.project_id)
    )
    round_id, _ = frozen_round(bench)
    result = service(bench).round_zip(round_id, "en")
    hex8 = bench.project_id.removeprefix("project_")[:8]
    assert result.filename == f"diagri-{hex8}-round-1.zip"


def test_zh_readme(bench):
    round_id, _ = frozen_round(bench)
    assert "缺了什么" in readme(opened(service(bench).round_zip(round_id, "zh")))


def test_two_stage_round_exports_both_stages(bench):
    seed_stages(bench, 2)
    round_id, first = frozen_round(bench)
    bench.pending("stage-2")
    started(bench, "stage-2", START + 100)
    second = snapshot_of(
        bench,
        [measurement(number=2, experiment="experiment-stage-2")],
        experiment="experiment-stage-2",
        start=START + 100,
    )
    names = opened(service(bench).round_zip(round_id, "en")).namelist()
    for number, snap in ((1, first), (2, second)):
        stage = f"stage-{number}-{snap.id.removeprefix('snap_')[:8]}"
        assert f"data/{stage}/measurements.csv" in names


def test_failure_mid_pack_raises_and_leaves_no_file(bench, monkeypatch, tmp_path):
    round_id, _ = frozen_round(bench)
    spool, folders = tmp_path / "spool", []

    def broken(file, source, target):
        folders.extend([source.parent, target.parent])
        raise RuntimeError("disk full")

    monkeypatch.setattr(bundle, "spreadsheet_copy", broken)
    with pytest.raises(RuntimeError, match="disk full"):
        ExportService(service(bench).sources, 10**9, tmp_dir=spool).round_zip(round_id, "en")
    assert {folder.parent for folder in folders} == {spool}  # the tables were in the export's own
    assert all(folder.name.startswith(bundle.TABLES_PREFIX) for folder in folders)
    assert list(spool.iterdir()) == []


def test_tables_a_killed_process_left_are_removed_by_the_next_export(bench, tmp_path):
    round_id, _ = frozen_round(bench)
    spool = tmp_path / "spool"
    (spool / f"{bundle.TABLES_PREFIX}old").mkdir(parents=True)
    (spool / f"{bundle.TABLES_PREFIX}old" / "sensor_readings.csv").write_text("left")
    ExportService(service(bench).sources, 10**9, tmp_dir=spool).round_zip(round_id, "en")
    assert list(spool.iterdir()) == []


def test_cited_snapshot_of_another_round_is_named_in_the_readme(bench):
    round_id, snap = frozen_round(bench)
    bench.round_id = bench.workflow.create_round(bench.project_id, "protocol-1", bench.designer)
    bench.pending("stage-9")
    other = snapshot_of(
        bench,
        [measurement(number=9, experiment="experiment-stage-9")],
        experiment="experiment-stage-9",
    )
    body = {"evidence_chain": [f"snapshot:{snap.id} v1", f"snapshot:{other.id}"]}
    publish(bench, round_id, body)
    text = readme(opened(service(bench).round_zip(round_id, "en")))
    assert other.id in text and "Round 2 of protocol-1" in text


def test_a_cited_id_outside_the_project_is_never_resolved(bench):
    round_id, snap = frozen_round(bench)
    foreign = snapshot_of(
        bench,
        [measurement(number=8, experiment="experiment-foreign")],
        experiment="experiment-foreign",
    )
    body = {"evidence_chain": [f"snapshot:{foreign.id}", "snapshot:snap_made_up"]}
    publish(bench, round_id, body)
    text = readme(opened(service(bench).round_zip(round_id, "en")))
    assert foreign.id not in text and "snap_made_up" not in text


def test_an_unfrozen_stage_is_named_in_the_readme(bench):
    seed_stages(bench, 2)
    round_id, _ = frozen_round(bench)
    bench.pending("stage-2")
    started(bench, "stage-2", START + 100)
    text = readme(opened(service(bench).round_zip(round_id, "en")))
    name = "Stage 2 · flowering (run sheet 2 of the round)"
    assert f"{name} started but has no complete, checked snapshot" in text


def redone_round(bench, experiment: str = "experiment-stage-2"):
    """The first stage stopped after its freeze and was done again; the round, both snapshots."""
    seed_stages(bench, 2)
    round_id, first = frozen_round(bench)
    store = bench.workflow.store
    store.update_stage(store.stage("stage-1"), state=StageState.STOPPED)
    bench.pending("stage-2")
    store.update_stage(store.stage("stage-2"), experiment_id=experiment)
    started(bench, "stage-2", START + 100)
    rows = [measurement(number=2, experiment=experiment)]
    return round_id, first, snapshot_of(bench, rows, experiment=experiment, start=START + 100)


@pytest.mark.parametrize("experiment", ["experiment-stage-1", "experiment-stage-2"])
def test_a_redone_stage_is_exported_as_the_same_stage(bench, experiment):
    round_id, *snaps = redone_round(bench, experiment)
    zipped = opened(service(bench).round_zip(round_id, "en"))
    text = readme(zipped)
    for sheet, snap in enumerate(snaps, start=1):
        folder = f"stage-1-{snap.id.removeprefix('snap_')[:8]}"
        assert f"data/{folder}/measurements.csv" in zipped.namelist()
        assert f"Stage 1 · vegetative (run sheet {sheet} of the round): `{snap.id}`" in text


def stage_table(zipped: zipfile.ZipFile, folder: str, kind: str = "data") -> list[dict]:
    text = zipped.read(f"{kind}/{folder}/stages.csv").decode("utf-8-sig")
    return list(csv.DictReader(io.StringIO(text, newline="")))


@pytest.mark.parametrize("experiment", ["experiment-stage-1", "experiment-stage-2"])
def test_the_snapshot_stage_has_the_place_its_folder_is_named_by(bench, experiment):
    round_id, *snaps = redone_round(bench, experiment)
    zipped = opened(service(bench).round_zip(round_id, "en"))
    for stage_id, snap in zip(("stage-1", "stage-2"), snaps, strict=True):
        rows = stage_table(zipped, f"stage-1-{snap.id.removeprefix('snap_')[:8]}")
        assert [r for r in rows if r["is_snapshot_stage"] == "true"] == [
            {
                "stage_id": stage_id,
                "protocol_stage": "1",
                "protocol_stage_name": "vegetative",
                "is_snapshot_stage": "true",
            }
        ]


def test_a_stage_name_like_a_formula_is_escaped_only_in_the_spreadsheet_copy(bench):
    workflow, designer = bench.workflow, bench.designer
    bench.project_id = workflow.create_project("lettuce light series", designer)
    protocol = make_protocol(
        project_id=bench.project_id, stages=("=1+1",), variables=("canopy_area_growth",)
    )
    workflow.save_protocol(protocol, designer)
    bench.round_id = workflow.create_round(bench.project_id, protocol.id, designer)
    round_id, snap = frozen_round(bench)
    zipped = opened(service(bench).round_zip(round_id, "en"))
    folder = f"stage-1-{snap.id.removeprefix('snap_')[:8]}"
    assert [r["protocol_stage_name"] for r in stage_table(zipped, folder)] == ["=1+1"]
    copied = stage_table(zipped, folder, "spreadsheet")
    assert [r["protocol_stage_name"] for r in copied] == ["'=1+1"]


def test_a_stage_that_was_not_recorded_is_exported_as_its_run_sheet(bench):
    round_id, _, second = redone_round(bench)
    db = bench.workflow.store.db
    db.execute("UPDATE wf_stages SET protocol_stage = NULL WHERE stage_id = 'stage-2'")
    zipped = opened(service(bench).round_zip(round_id, "en"))
    folder = f"run-sheet-2-{second.id.removeprefix('snap_')[:8]}"
    assert f"data/{folder}/measurements.csv" in zipped.namelist()
    assert f"Run sheet 2 of the round (stage not recorded): `{second.id}`" in readme(zipped)


def test_readme_is_written_last(bench):
    round_id, *_ = full_round(bench)
    assert opened(service(bench).round_zip(round_id, "en")).namelist()[-1] == "README.md"


def test_a_project_round_refused_for_holdouts_leaves_nothing_behind(bench):
    first, _ = frozen_round(bench)
    bench.round_id = bench.workflow.create_round(bench.project_id, "protocol-1", bench.designer)
    bench.pending("stage-2")
    started(bench, "stage-2", START + 100)
    held = measurement(
        number=7, batch="b9", experiment="experiment-stage-2", measured_at=START + 101
    )
    second = snapshot_of(bench, [held], experiment="experiment-stage-2", start=START + 100)
    bench.workflow.store.update_round(bench.round_id, snapshot_id=second.id)
    bench.db.execute(
        "INSERT INTO holdouts(holdout_id, project_id, batch_ids, outcome_fields, registered_at, "
        "development_batches) VALUES (?, ?, ?, ?, ?, ?)",
        ("h1", bench.project_id, '["b9"]', '["canopy_area_growth"]', START, '["b1", "b2"]'),
    )
    zipped = opened(service(bench).project_zip(bench.project_id, "en", "alice"))
    assert not [n for n in zipped.namelist() if n.startswith("round-2/")]
    assert "held-out outcome data" in readme(zipped)
    assert "round-1/README.md" in zipped.namelist()


def test_exports_run_one_at_a_time(bench, monkeypatch):
    import threading
    import time

    round_id, _ = frozen_round(bench)
    active, peak, real = [0], [0], bundle.spreadsheet_copy

    def slow(file, source, target):
        active[0] += 1
        peak[0] = max(peak[0], active[0])
        time.sleep(0.002)
        active[0] -= 1
        return real(file, source, target)

    monkeypatch.setattr(bundle, "spreadsheet_copy", slow)
    exporter = service(bench)
    threads = [threading.Thread(target=exporter.round_zip, args=(round_id, "en")) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert peak[0] == 1


def test_the_spool_lives_in_the_given_folder(bench, monkeypatch, tmp_path):
    from growbridge.export import service as service_module

    seen = []
    real = service_module.SpooledTemporaryFile

    def spy(*args, **kwargs):
        seen.append(kwargs.get("dir"))
        return real(*args, **kwargs)

    monkeypatch.setattr(service_module, "SpooledTemporaryFile", spy)
    round_id, _ = frozen_round(bench)
    sources = service(bench).sources
    ExportService(sources, 10**9, tmp_dir=tmp_path / "spool").round_zip(round_id, "en")
    assert seen == [str(tmp_path / "spool")]


def test_settings_carry_the_export_limits(tmp_path):
    import pydantic

    from growbridge.config import Settings

    settings = Settings(device="SIMULATED", token="x" * 32, data_dir=tmp_path)
    assert settings.export_max_run_output_bytes == 200_000_000
    assert settings.export_max_bytes == 1_000_000_000
    with pytest.raises(pydantic.ValidationError):
        Settings(device="SIMULATED", token="x" * 32, data_dir=tmp_path, export_max_bytes=0)
