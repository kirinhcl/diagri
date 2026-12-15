"""Copy a data directory while the service may be writing to it, and relocate stored paths.

Databases are copied through the online backup API (one consistent snapshot each, writers are
never locked out); ``-wal``/``-shm``/``-journal`` side files and the model-trace directory are
left behind. Report artifacts are stored with their absolute path inside database columns, so
``relocate_paths`` rewrites those paths in the copy to point at the copy. Links are never
followed: an entry that is not a regular file or a directory stops the copy (see
``copy_data_dir``).
"""

import shutil
import sqlite3
import stat
from pathlib import Path

from growbridge.agents.trace import TRACE_DIR
from growbridge.archive.backup import copy_database
from growbridge.literature.store import SOURCES_DIR

DATABASE_SUFFIX = ".sqlite3"
SKIPPED_SUFFIXES = ("-wal", "-shm", "-journal")
DIR_MODE = 0o700
# at the data directory's root: traces are never copied; the source store is shared, read-only
ROOT_LEFT_OUT = (TRACE_DIR, SOURCES_DIR)


class UnsupportedEntryError(OSError):
    """The data directory holds an entry that is neither a regular file nor a directory."""


def copy_data_dir(source: Path, target: Path, *, immutable: bool = False) -> None:
    """Copy ``source`` to the not yet existing ``target`` without writing to ``source``.

    The copy holds only what ``source`` itself holds: its regular files and directories. Links
    are never followed, so nothing outside ``source`` can enter the copy. An entry the copy would
    take that is neither (a symbolic link, dangling or not, a named pipe, a socket, a device)
    raises ``UnsupportedEntryError`` naming it instead of being skipped: the copy is a research
    record and must not silently differ from ``source``. Entries left behind by name (the trace
    directory, SQLite side files) are left behind whatever their kind. ``source`` itself may be
    a link to the data directory.

    The check guards against links left in ``source``, not against a writer racing the copy:
    an entry is checked, then copied by path, so a regular file replaced by a link between the
    two steps would still be followed. Nothing that writes a data directory makes links. A hard
    link is a regular file and is copied like one.

    On any error ``target`` is removed again, so a failed copy leaves no partial record."""
    if target.exists():
        raise FileExistsError(f"copy target already exists: {target}")
    target.mkdir(mode=DIR_MODE, parents=True)
    try:
        target.chmod(DIR_MODE)
        _copy_tree(source, target, is_root=True, immutable=immutable)
    except BaseException as error:
        _remove_partial_copy(target, error)
        raise


def _copy_tree(source: Path, target: Path, *, is_root: bool, immutable: bool) -> None:
    for entry in sorted(source.iterdir()):
        if is_root and entry.name in ROOT_LEFT_OUT:
            continue
        destination = target / entry.name
        if entry.is_dir() and not entry.is_symlink():
            destination.mkdir(mode=DIR_MODE)
            destination.chmod(DIR_MODE)
            _copy_tree(entry, destination, is_root=False, immutable=immutable)
        elif entry.name.endswith(SKIPPED_SUFFIXES):
            continue
        else:
            _require_regular_file(entry)
            if entry.name.endswith(DATABASE_SUFFIX):
                copy_database(str(entry), destination, immutable=immutable)
            else:
                shutil.copy2(entry, destination)


_ENTRY_KINDS = (
    (stat.S_ISLNK, "symbolic link"),
    (stat.S_ISFIFO, "named pipe"),
    (stat.S_ISSOCK, "socket"),
    (stat.S_ISBLK, "block device"),
    (stat.S_ISCHR, "character device"),
)


def _require_regular_file(entry: Path) -> None:
    """Raise ``UnsupportedEntryError`` unless ``entry`` itself, not what it links to, is a
    regular file."""
    mode = entry.lstat().st_mode
    if stat.S_ISREG(mode):
        return
    kind = next((name for is_kind, name in _ENTRY_KINDS if is_kind(mode)), "special file")
    raise UnsupportedEntryError(
        f"cannot copy {entry}: it is a {kind}, and a data directory copy holds only regular "
        "files and directories"
    )


def _remove_partial_copy(target: Path, error: BaseException) -> None:
    try:
        shutil.rmtree(target)
    except OSError as cleanup:
        error.add_note(f"the partial copy at {target} could not be removed: {cleanup}")


def relocate_paths(data_dir: Path, old: str, new: str) -> int:
    """Rewrite ``old`` path prefixes to ``new`` in every text column of every database."""
    changed = 0
    for database in sorted(data_dir.rglob(f"*{DATABASE_SUFFIX}")):
        changed += _relocate_database(database, old, new)
    return changed


def _relocate_database(path: Path, old: str, new: str) -> int:
    connection = sqlite3.connect(path, isolation_level=None)
    changed = 0
    try:
        connection.execute("BEGIN IMMEDIATE")
        try:
            for table in _tables(connection):
                changed += _relocate_table(connection, table, old, new)
        except BaseException:
            connection.execute("ROLLBACK")
            raise
        connection.execute("COMMIT")
    finally:
        connection.close()
    return changed


def _tables(connection: sqlite3.Connection) -> list[str]:
    rows = connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    )
    return [row[0] for row in rows]


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _relocate_table(connection: sqlite3.Connection, table: str, old: str, new: str) -> int:
    columns = [
        _quote(row[1])
        for row in connection.execute(f"PRAGMA table_info({_quote(table)})")
        if "TEXT" in (row[2] or "").upper()
    ]
    if not columns:
        return 0
    assignments = ", ".join(
        f"{c} = CASE WHEN typeof({c}) = 'text' THEN "
        f"CASE WHEN {c} = :old THEN :new ELSE replace({c}, :old_slash, :new_slash) END "
        f"ELSE {c} END"
        for c in columns
    )
    matches = " OR ".join(
        f"(typeof({c}) = 'text' AND ({c} = :old OR instr({c}, :old_slash) > 0))" for c in columns
    )
    params = {"old": old, "new": new, "old_slash": old + "/", "new_slash": new + "/"}
    cursor = connection.execute(f"UPDATE {_quote(table)} SET {assignments} WHERE {matches}", params)
    return cursor.rowcount
