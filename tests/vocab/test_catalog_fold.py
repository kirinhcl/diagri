import json
import shutil
import sys
from pathlib import Path

import pytest
from photoperiod_support import photoperiod_catalog

import growbridge.vocab
from growbridge.archive.db import Database
from growbridge.cli import main
from growbridge.vocab import load_catalog, packaged_catalog, packaged_text
from growbridge.vocab.catalog import CatalogError, Variable
from growbridge.vocab.fold import FoldResult, fold_entries, lock_problems, write_folded
from growbridge.vocab.proposals import CatalogProposals

VOCAB = Path(growbridge.vocab.__file__).parent
LOCK = json.loads((VOCAB / "catalog.lock.json").read_text())
FINAL_LINE = (
    "Do not change the defining fields (id, kind, quantity, unit, method, min, max) of a "
    "folded entry before committing; labels and refs may change."
)
SPAD = Variable(
    id="leaf_spad",
    kind="manual",
    label_en='Leaf "SPAD"',
    label_zh="叶片 SPAD",
    quantity="score",
    unit="1",
    method="SPAD-502, three readings",
    min=0,
    max=80,
)


def test_folded_files_pass_the_catalog_and_lock_rules():
    result = fold_entries(packaged_text(), LOCK, (SPAD,))
    catalog = load_catalog(result.toml_text)
    assert catalog.version == packaged_catalog().version + 1 and catalog.get("leaf_spad") == SPAD
    assert lock_problems(catalog, result.lock) == () and result.folded == ("leaf_spad",)
    assert result.lock["entries"]["leaf_spad"] == SPAD.defining_digest()


def test_the_packaged_files_have_no_lock_problems():
    assert lock_problems(packaged_catalog(), LOCK) == ()


def test_a_conflicting_entry_is_skipped_and_the_rest_folded():
    other = packaged_catalog().get("canopy_area_growth").model_copy(update={"method": "x"})
    result = fold_entries(packaged_text(), LOCK, (other, SPAD))
    assert result.folded == ("leaf_spad",)
    assert [c.variable_id for c in result.skipped] == ["canopy_area_growth"]


def test_an_entry_already_released_is_neither_folded_nor_skipped():
    result = fold_entries(packaged_text(), LOCK, (packaged_catalog().get("canopy_area_growth"),))
    assert result.folded == () and result.skipped == () and result.toml_text == packaged_text()
    assert result.lock == LOCK


def test_an_id_equal_to_an_existing_alias_is_skipped():
    alias = next(a for v in packaged_catalog().variables for a in v.aliases)
    entry = SPAD.model_copy(update={"id": alias})
    result = fold_entries(packaged_text(), LOCK, (entry,))
    assert result.folded == () and [c.clash for c in result.skipped] == ["alias"]


def test_two_entries_with_one_id_in_one_run_fold_the_first_and_skip_the_second():
    second = SPAD.model_copy(update={"method": "SPAD-502, five readings"})
    result = fold_entries(packaged_text(), LOCK, (SPAD, second))
    assert result.folded == ("leaf_spad",)
    assert [c.variable_id for c in result.skipped] == ["leaf_spad"]
    assert load_catalog(result.toml_text).get("leaf_spad") == SPAD


def test_the_same_entry_twice_in_one_run_folds_once_and_skips_nothing():
    result = fold_entries(packaged_text(), LOCK, (SPAD, SPAD))
    assert result.folded == ("leaf_spad",) and result.skipped == ()


def test_a_result_that_fails_the_self_check_raises_before_anything_is_returned():
    broken = SPAD.model_copy(update={"refs": ("NOPE:1",)})
    with pytest.raises(CatalogError):
        fold_entries(packaged_text(), LOCK, (broken,))


def test_lock_problems_names_each_broken_rule():
    catalog = packaged_catalog()
    bad = {"versions": {}, "entries": {**LOCK["entries"], "gone": "x"}}
    bad["entries"]["canopy_area_growth"] = "0" * 64
    problems = " ".join(lock_problems(catalog, bad))
    assert str(catalog.version) in problems and "canopy_area_growth" in problems
    assert "gone" in problems


def test_fold_result_is_frozen():
    result = fold_entries(packaged_text(), LOCK, ())
    assert isinstance(result, FoldResult)
    with pytest.raises(AttributeError):
        result.folded = ("x",)


@pytest.fixture
def main_with(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    config = tmp_path / "config.toml"
    config.write_text(f'device = "SIMULATED"\ntoken = "{"t" * 32}"\ndata_dir = "{data_dir}"\n')
    vocab = tmp_path / "vocab"
    vocab.mkdir()
    for name in ("catalog.toml", "catalog.lock.json"):
        shutil.copy(VOCAB / name, vocab / name)

    def invoke(*args):
        monkeypatch.setattr(sys, "argv", ["growbridge", "--config", str(config), *args])
        main()

    invoke.data_dir, invoke.vocab = data_dir, vocab
    return invoke


def confirm(data_dir, clock, *entries):
    db = Database(data_dir / "workflow.sqlite3")
    ledger = CatalogProposals(db, clock)
    for entry in entries:
        ledger.review(ledger.propose(entry, "operator:alice").proposal.id, "confirmed", "root")
    db.close()


def test_the_cli_writes_both_files(main_with, clock, capsys):
    confirm(main_with.data_dir, clock, SPAD)
    main_with("catalog", "fold", "--vocab-dir", str(main_with.vocab))
    out = capsys.readouterr().out
    assert "leaf_spad" in out and out.rstrip().splitlines()[-1] == FINAL_LINE
    text = (main_with.vocab / "catalog.toml").read_text()
    lock = json.loads((main_with.vocab / "catalog.lock.json").read_text())
    catalog = load_catalog(text)
    assert catalog.get("leaf_spad") == SPAD and lock_problems(catalog, lock) == ()
    assert (main_with.vocab / "catalog.lock.json").read_text().endswith("}\n")


def test_the_cli_writes_nothing_when_all_are_skipped(main_with, clock, capsys):
    clash = packaged_catalog().get("canopy_area_growth").model_copy(update={"method": "x"})
    confirm(main_with.data_dir, clock, clash)
    before = {n: (main_with.vocab / n).read_bytes() for n in ("catalog.toml", "catalog.lock.json")}
    with pytest.raises(SystemExit) as exit_info:
        main_with("catalog", "fold", "--vocab-dir", str(main_with.vocab))
    assert exit_info.value.code == 1 and "canopy_area_growth" in capsys.readouterr().out
    after = {n: (main_with.vocab / n).read_bytes() for n in before}
    assert after == before


def test_the_cli_exits_zero_and_writes_nothing_when_there_is_nothing_to_fold(main_with, clock):
    confirm(main_with.data_dir, clock)
    before = (main_with.vocab / "catalog.toml").read_bytes()
    main_with("catalog", "fold", "--vocab-dir", str(main_with.vocab))
    assert (main_with.vocab / "catalog.toml").read_bytes() == before


def test_the_cli_exits_one_without_creating_a_missing_workflow_database(main_with, capsys):
    path = main_with.data_dir / "workflow.sqlite3"
    with pytest.raises(SystemExit) as exit_info:
        main_with("catalog", "fold", "--vocab-dir", str(main_with.vocab))
    assert exit_info.value.code == 1
    assert str(path) in capsys.readouterr().err and not path.exists()


NAMES = ("catalog.toml", "catalog.lock.json")
SPAD_B = SPAD.model_copy(update={"id": "a_leaf_spad", "label_en": "Leaf SPAD B"})


def snapshot(vocab):
    return {n: (vocab / n).read_bytes() for n in NAMES}


def leftovers(vocab):
    return sorted(p.name for p in vocab.iterdir() if p.name not in NAMES)


def test_a_mixed_fold_folds_only_the_new_entries(main_with, clock, capsys):
    confirm(main_with.data_dir, clock, SPAD)
    main_with("catalog", "fold", "--vocab-dir", str(main_with.vocab))
    capsys.readouterr()
    confirm(main_with.data_dir, clock, SPAD_B)
    main_with("catalog", "fold", "--vocab-dir", str(main_with.vocab))
    out = capsys.readouterr().out.splitlines()
    assert out == ["folded: a_leaf_spad", FINAL_LINE]
    catalog = load_catalog((main_with.vocab / "catalog.toml").read_text())
    assert catalog.version == packaged_catalog().version + 2
    assert catalog.get("leaf_spad") == SPAD and catalog.get("a_leaf_spad") == SPAD_B


def test_a_second_run_folds_nothing_and_prints_no_reminder(main_with, clock, capsys):
    confirm(main_with.data_dir, clock, SPAD)
    main_with("catalog", "fold", "--vocab-dir", str(main_with.vocab))
    before = snapshot(main_with.vocab)
    capsys.readouterr()
    main_with("catalog", "fold", "--vocab-dir", str(main_with.vocab))
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""
    assert snapshot(main_with.vocab) == before and leftovers(main_with.vocab) == []


def test_the_written_lock_is_sorted_and_matches_the_written_catalog(main_with, clock):
    confirm(main_with.data_dir, clock, SPAD, SPAD_B)
    main_with("catalog", "fold", "--vocab-dir", str(main_with.vocab))
    text = (main_with.vocab / "catalog.toml").read_text()
    lock = json.loads((main_with.vocab / "catalog.lock.json").read_text())
    assert list(lock["entries"]) == sorted(lock["entries"])
    assert text.index('id = "leaf_spad"') < text.index('id = "a_leaf_spad"')
    assert lock_problems(load_catalog(text), lock) == ()


@pytest.mark.parametrize("failing_call", [1, 2])
def test_a_failed_write_leaves_both_files_unchanged(
    main_with, clock, capsys, monkeypatch, failing_call
):
    import growbridge.vocab.fold as fold

    confirm(main_with.data_dir, clock, SPAD)
    before = snapshot(main_with.vocab)
    real_replace, calls = fold.os.replace, []

    def replace(src, dst):
        calls.append(dst)
        if len(calls) == failing_call:
            raise OSError("disk full")
        real_replace(src, dst)

    monkeypatch.setattr(fold.os, "replace", replace)
    with pytest.raises(SystemExit) as exit_info:
        main_with("catalog", "fold", "--vocab-dir", str(main_with.vocab))
    captured = capsys.readouterr()
    assert exit_info.value.code == 1
    assert "catalog fold refused: " in captured.err and "disk full" in captured.err
    assert FINAL_LINE not in captured.out and "folded:" not in captured.out
    assert snapshot(main_with.vocab) == before and leftovers(main_with.vocab) == []


def test_a_failed_temporary_write_leaves_both_files_unchanged(
    main_with, clock, capsys, monkeypatch
):
    import growbridge.vocab.fold as fold

    confirm(main_with.data_dir, clock, SPAD)
    before = snapshot(main_with.vocab)
    real_fsync, calls = fold.os.fsync, []

    def fsync(fd):
        calls.append(fd)
        if len(calls) == 2:
            raise OSError("no space left")
        real_fsync(fd)

    monkeypatch.setattr(fold.os, "fsync", fsync)
    with pytest.raises(SystemExit) as exit_info:
        main_with("catalog", "fold", "--vocab-dir", str(main_with.vocab))
    assert exit_info.value.code == 1
    assert "catalog fold refused: no space left" in capsys.readouterr().err
    assert snapshot(main_with.vocab) == before and leftovers(main_with.vocab) == []


def test_an_unreadable_workflow_database_is_refused(main_with, capsys):
    (main_with.data_dir / "workflow.sqlite3").write_bytes(b"not a database, " * 64)
    before = snapshot(main_with.vocab)
    with pytest.raises(SystemExit) as exit_info:
        main_with("catalog", "fold", "--vocab-dir", str(main_with.vocab))
    captured = capsys.readouterr()
    assert exit_info.value.code == 1 and captured.out == ""
    assert captured.err.startswith("catalog fold refused: ")
    assert snapshot(main_with.vocab) == before and leftovers(main_with.vocab) == []


def failing_replace(monkeypatch, failures):
    """os.replace in the fold module raises failures[n] on its n-th call (1-based)."""
    import growbridge.vocab.fold as fold

    real_replace, calls = fold.os.replace, []

    def replace(src, dst):
        calls.append(dst)
        if len(calls) in failures:
            raise failures[len(calls)]
        real_replace(src, dst)

    monkeypatch.setattr(fold.os, "replace", replace)


def test_a_failed_restore_says_which_file_was_replaced(main_with, clock, capsys, monkeypatch):
    confirm(main_with.data_dir, clock, SPAD)
    before = snapshot(main_with.vocab)
    failing_replace(monkeypatch, {2: OSError("disk full"), 3: OSError("still full")})
    with pytest.raises(SystemExit) as exit_info:
        main_with("catalog", "fold", "--vocab-dir", str(main_with.vocab))
    err = capsys.readouterr().err
    assert exit_info.value.code == 1 and err.startswith("catalog fold refused: ")
    assert "catalog.toml was replaced" in err and "catalog.lock.json was not" in err
    assert "out of step" in err and "still full" in err
    after = snapshot(main_with.vocab)
    assert after["catalog.lock.json"] == before["catalog.lock.json"]
    assert after["catalog.toml"] != before["catalog.toml"]
    assert leftovers(main_with.vocab) == []


def test_a_failed_restore_is_chained_from_the_original_error(tmp_path, monkeypatch):
    for name in NAMES:
        shutil.copy(VOCAB / name, tmp_path / name)
    original = OSError("disk full")
    failing_replace(monkeypatch, {2: original, 3: OSError("still full")})
    result = fold_entries(packaged_text(), LOCK, (SPAD,))
    with pytest.raises(OSError, match="out of step") as raised:
        write_folded(tmp_path / NAMES[0], tmp_path / NAMES[1], result)
    assert raised.value.__cause__ is original


def test_an_interrupt_between_the_replaces_restores_the_first_file(tmp_path, monkeypatch):
    for name in NAMES:
        shutil.copy(VOCAB / name, tmp_path / name)
    before = snapshot(tmp_path)
    failing_replace(monkeypatch, {2: KeyboardInterrupt()})
    result = fold_entries(packaged_text(), LOCK, (SPAD,))
    with pytest.raises(KeyboardInterrupt):
        write_folded(tmp_path / NAMES[0], tmp_path / NAMES[1], result)
    assert snapshot(tmp_path) == before and leftovers(tmp_path) == []


def test_a_folded_factor_keeps_its_applies_and_digest():
    entry = photoperiod_catalog().get("photoperiod")
    result = fold_entries(packaged_text(), LOCK, (entry,))
    folded = load_catalog(result.toml_text).get("photoperiod")
    assert folded.applies == entry.applies and folded.applies is not None
    assert folded.defining_digest() == entry.defining_digest()
    assert result.lock["entries"]["photoperiod"] == entry.defining_digest()
    assert lock_problems(load_catalog(result.toml_text), result.lock) == ()
