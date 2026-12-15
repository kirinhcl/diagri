import os
import sqlite3
import stat
from pathlib import Path

import pytest

from growbridge.archive.datacopy import UnsupportedEntryError, copy_data_dir, relocate_paths


def _make_db(path: Path, ddl: str, rows: list[tuple]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.execute(ddl)
    for row in rows:
        db.execute(f"INSERT INTO t VALUES ({','.join('?' * len(row))})", row)
    db.commit()
    db.close()


def _values(path: Path) -> list[tuple]:
    db = sqlite3.connect(path)
    try:
        return db.execute("SELECT * FROM t").fetchall()
    finally:
        db.close()


def test_copies_databases_files_and_skips_traces(tmp_path):
    src = tmp_path / "src"
    _make_db(src / "archive.sqlite3", "CREATE TABLE t(v TEXT)", [("row",)])
    (src / "agent_work" / "reports").mkdir(parents=True)
    (src / "agent_work" / "reports" / "r.json").write_text("{}")
    (src / "host_id").write_text("host-1")
    (src / "model_traces").mkdir()
    (src / "model_traces" / "x.jsonl").write_text("{}")
    (src / "archive.sqlite3-wal").write_text("junk")

    copy_data_dir(src, tmp_path / "copy")

    copy = tmp_path / "copy"
    assert _values(copy / "archive.sqlite3") == [("row",)]
    assert (copy / "agent_work" / "reports" / "r.json").read_text() == "{}"
    assert (copy / "host_id").read_text() == "host-1"
    assert not (copy / "model_traces").exists()
    assert not (copy / "archive.sqlite3-wal").exists()


def test_copy_includes_uncheckpointed_wal_writes(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    db = sqlite3.connect(src / "a.sqlite3")
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE t(v TEXT)")
    db.execute("INSERT INTO t VALUES ('x')")
    db.commit()
    try:
        copy_data_dir(src, tmp_path / "copy")
    finally:
        db.close()
    assert _values(tmp_path / "copy" / "a.sqlite3") == [("x",)]


def test_target_must_not_exist(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (tmp_path / "copy").mkdir()
    with pytest.raises(FileExistsError):
        copy_data_dir(src, tmp_path / "copy")


def test_copy_dirs_are_0700(tmp_path):
    src = tmp_path / "src"
    (src / "agent_work" / "reports").mkdir(parents=True)
    (src / "agent_work" / "reports" / "r.json").write_text("{}")
    copy_data_dir(src, tmp_path / "copy")
    for rel in (".", "agent_work", "agent_work/reports"):
        mode = stat.S_IMODE((tmp_path / "copy" / rel).stat().st_mode)
        assert mode == 0o700, rel


def _link_to_outside_file(src: Path, outside: Path) -> Path:
    (outside / "secret.txt").write_text("host file")
    link = src / "notes.txt"
    link.symlink_to(outside / "secret.txt")
    return link


def _link_to_outside_dir(src: Path, outside: Path) -> Path:
    (outside / "etc").mkdir()
    (outside / "etc" / "secret.txt").write_text("host file")
    link = src / "reports"
    link.symlink_to(outside / "etc", target_is_directory=True)
    return link


def _dangling_link(src: Path, outside: Path) -> Path:
    link = src / "gone.txt"
    link.symlink_to(outside / "missing.txt")
    return link


def _link_named_like_a_database(src: Path, outside: Path) -> Path:
    _make_db(outside / "other.sqlite3", "CREATE TABLE t(v TEXT)", [("host",)])
    link = src / "archive.sqlite3"
    link.symlink_to(outside / "other.sqlite3")
    return link


def _fifo(src: Path, outside: Path) -> Path:
    pipe = src / "pipe"
    os.mkfifo(pipe)
    return pipe


ODD_ENTRIES = [
    pytest.param(_link_to_outside_file, "symbolic link", id="link-to-file"),
    pytest.param(_link_to_outside_dir, "symbolic link", id="link-to-dir"),
    pytest.param(_dangling_link, "symbolic link", id="dangling-link"),
    pytest.param(_link_named_like_a_database, "symbolic link", id="link-to-database"),
    pytest.param(_fifo, "named pipe", id="fifo"),
]


@pytest.mark.parametrize(("make", "kind"), ODD_ENTRIES)
def test_refuses_an_entry_that_is_not_a_regular_file_or_directory(tmp_path, make, kind):
    src, outside = tmp_path / "src", tmp_path / "outside"
    src.mkdir()
    outside.mkdir()
    entry = make(src, outside)

    with pytest.raises(UnsupportedEntryError) as info:
        copy_data_dir(src, tmp_path / "copy")

    assert str(entry) in str(info.value)
    assert kind in str(info.value)


def test_refuses_a_link_inside_a_subdirectory(tmp_path):
    src, outside = tmp_path / "src", tmp_path / "outside"
    (src / "agent_work").mkdir(parents=True)
    outside.mkdir()
    entry = _link_to_outside_file(src / "agent_work", outside)

    with pytest.raises(UnsupportedEntryError, match="symbolic link") as info:
        copy_data_dir(src, tmp_path / "copy")

    assert str(entry) in str(info.value)


def test_a_refused_copy_leaves_no_partial_target(tmp_path):
    src, outside = tmp_path / "src", tmp_path / "outside"
    src.mkdir()
    outside.mkdir()
    (src / "a_first.txt").write_text("copied before the link is reached")
    _link_to_outside_file(src, outside)

    with pytest.raises(UnsupportedEntryError):
        copy_data_dir(src, tmp_path / "copy")

    assert not (tmp_path / "copy").exists()


def test_a_failed_cleanup_is_added_to_the_error(tmp_path, monkeypatch):
    src, outside = tmp_path / "src", tmp_path / "outside"
    src.mkdir()
    outside.mkdir()
    _link_to_outside_file(src, outside)

    def stuck(path):
        raise PermissionError(f"cannot remove {path}")

    monkeypatch.setattr("growbridge.archive.datacopy.shutil.rmtree", stuck)

    with pytest.raises(UnsupportedEntryError) as info:
        copy_data_dir(src, tmp_path / "copy")

    assert any("could not be removed" in note for note in info.value.__notes__)


def test_the_source_itself_may_be_a_link_to_the_data_directory(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (real / "host_id").write_text("host-1")
    (tmp_path / "data").symlink_to(real, target_is_directory=True)

    copy_data_dir(tmp_path / "data", tmp_path / "copy")

    assert (tmp_path / "copy" / "host_id").read_text() == "host-1"


def test_a_link_named_like_a_side_file_is_left_behind_like_one(tmp_path):
    src, outside = tmp_path / "src", tmp_path / "outside"
    src.mkdir()
    outside.mkdir()
    (outside / "x").write_text("host file")
    (src / "archive.sqlite3-wal").symlink_to(outside / "x")

    copy_data_dir(src, tmp_path / "copy")

    assert list((tmp_path / "copy").iterdir()) == []


def test_relocate_rewrites_paths_inside_json_bodies(tmp_path):
    db = tmp_path / "a.sqlite3"
    _make_db(
        db,
        "CREATE TABLE t(body TEXT)",
        [('{"path": "/x/data/agent_work/r.json"}',), ('{"other": 1}',)],
    )
    assert relocate_paths(tmp_path, "/x/data", "/y/copy") == 1
    assert _values(db) == [('{"path": "/y/copy/agent_work/r.json"}',), ('{"other": 1}',)]


def test_relocate_sets_values_equal_to_old(tmp_path):
    db = tmp_path / "a.sqlite3"
    _make_db(db, "CREATE TABLE t(v TEXT)", [("/x/data",)])
    assert relocate_paths(tmp_path, "/x/data", "/y/copy") == 1
    assert _values(db) == [("/y/copy",)]


def test_relocate_leaves_a_longer_sibling_path_alone(tmp_path):
    db = tmp_path / "a.sqlite3"
    _make_db(db, "CREATE TABLE t(v TEXT)", [("/x/database/a",), ("/x/data/a",)])
    assert relocate_paths(tmp_path, "/x/data", "/y/copy") == 1
    assert _values(db) == [("/x/database/a",), ("/y/copy/a",)]


def test_relocate_skips_non_text_columns(tmp_path):
    db = tmp_path / "a.sqlite3"
    _make_db(db, "CREATE TABLE t(v BLOB)", [(b"/x/data/a",)])
    assert relocate_paths(tmp_path, "/x/data", "/y/copy") == 0
    assert _values(db) == [(b"/x/data/a",)]


def test_the_copy_leaves_out_the_source_store(tmp_path):
    src = tmp_path / "src"
    _make_db(src / "archive.sqlite3", "CREATE TABLE t(v TEXT)", [("row",)])
    (src / "sources").mkdir()
    (src / "sources" / ("a" * 64)).write_bytes(b"page")
    (src / "agent_work" / "sources").mkdir(parents=True)
    (src / "agent_work" / "sources" / "keep.txt").write_text("not the store")

    copy_data_dir(src, tmp_path / "copy")

    copy = tmp_path / "copy"
    assert not (copy / "sources").exists()
    assert _values(copy / "archive.sqlite3") == [("row",)]
    assert (copy / "agent_work" / "sources" / "keep.txt").read_text() == "not the store"
