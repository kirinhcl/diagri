"""Which SQLite errors mean "this file cannot be written now", and which are a mistake of the
program; and that a damaged file is remembered."""

import sqlite3

import pytest

from growbridge.archive.db import Database, cannot_write, is_busy

CANNOT = {
    sqlite3.SQLITE_BUSY: "locked",
    sqlite3.SQLITE_FULL: "full",
    sqlite3.SQLITE_READONLY: "readonly",
    sqlite3.SQLITE_IOERR: "io",
    sqlite3.SQLITE_CANTOPEN: "io",
    sqlite3.SQLITE_CORRUPT: "damaged",
    sqlite3.SQLITE_NOTADB: "damaged",
}
EXTENDED = {
    sqlite3.SQLITE_BUSY_SNAPSHOT: "locked",
    sqlite3.SQLITE_READONLY_DBMOVED: "readonly",
    sqlite3.SQLITE_IOERR_WRITE: "io",
    sqlite3.SQLITE_IOERR_FSYNC: "io",
    sqlite3.SQLITE_CORRUPT_VTAB: "damaged",
}
OTHERS = [
    sqlite3.SQLITE_ERROR,
    sqlite3.SQLITE_CONSTRAINT,
    sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY,
    sqlite3.SQLITE_MISUSE,
    sqlite3.SQLITE_LOCKED,
    sqlite3.SQLITE_NOMEM,
    sqlite3.SQLITE_INTERRUPT,
]
PAGE = 4096
NONSENSE = b"\xa5"


def error(code: int) -> sqlite3.OperationalError:
    made = sqlite3.OperationalError("simulated")
    made.sqlite_errorcode = code
    return made


@pytest.mark.parametrize(("code", "cause"), [*CANNOT.items(), *EXTENDED.items()])
def test_these_codes_mean_the_file_cannot_be_written(code, cause):
    assert cannot_write(error(code)) == cause
    assert is_busy(error(code)) is (cause == "locked")


@pytest.mark.parametrize("code", OTHERS)
def test_other_codes_are_a_mistake_of_the_program(code):
    assert cannot_write(error(code)) is None


def test_an_error_without_a_code_does_not_count(db):
    db.connection.close()
    with pytest.raises(sqlite3.ProgrammingError) as closed:
        db.connection.execute("SELECT 1")

    assert cannot_write(closed.value) is None
    assert cannot_write(sqlite3.OperationalError("database or disk is full")) is None
    assert cannot_write(OSError(28, "No space left on device")) is None


def test_the_real_errors_of_a_full_and_of_a_read_only_file(db):
    db.execute("CREATE TABLE item(body BLOB)")
    db.execute(f"PRAGMA max_page_count = {db.one('PRAGMA page_count')[0]}")
    with pytest.raises(sqlite3.Error) as full, db.transaction():
        for _ in range(100):
            db.execute("INSERT INTO item VALUES (zeroblob(3000))")
    db.execute("PRAGMA query_only = ON")
    with pytest.raises(sqlite3.Error) as readonly, db.transaction():
        db.execute("INSERT INTO item VALUES (1)")

    assert cannot_write(full.value) == "full" and cannot_write(readonly.value) == "readonly"
    assert not db.connection.in_transaction and db.damaged is None


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("code", [sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB])
def test_the_damage_of_another_file_met_inside_a_block_is_not_this_ones(db, code, nested):
    db.execute("CREATE TABLE item(body BLOB)")

    with pytest.raises(sqlite3.OperationalError), db.transaction():
        db.execute("INSERT INTO item VALUES (1)")
        if nested:
            with db.transaction():
                raise error(code)
        raise error(code)

    assert db.damaged is None and db.query("SELECT * FROM item") == []


class Failing:
    """The connection, whose statements beginning with ``word`` find the file damaged."""

    def __init__(self, real, word):
        self.real, self.word = real, word

    def execute(self, sql, params=()):
        if sql.startswith(self.word):
            raise error(sqlite3.SQLITE_CORRUPT)
        return self.real.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self.real, name)


@pytest.mark.parametrize("word", ["COMMIT", "SAVEPOINT", "RELEASE", "ROLLBACK TO", "ROLLBACK"])
def test_damage_found_by_a_statement_of_the_transaction_itself_is_remembered(db, word):
    db.execute("CREATE TABLE item(body BLOB)")
    real = db.connection
    db.connection = Failing(real, word)

    with pytest.raises((sqlite3.OperationalError, KeyError)), db.transaction():
        with db.transaction():
            db.execute("INSERT INTO item VALUES (1)")
            if word.startswith("ROLLBACK"):
                raise KeyError("something else")

    db.connection = real
    assert db.damaged is not None


@pytest.mark.parametrize("access", ["write", "read", "later row"])
def test_a_damaged_file_is_remembered(tmp_path, access):
    path = tmp_path / "damaged.sqlite3"
    db = Database(path)
    db.execute("CREATE TABLE item(body BLOB)")
    for _ in range(50):
        db.execute("INSERT INTO item VALUES (zeroblob(1000))")
    db.connection.close()  # everything is in the file itself now
    size = path.stat().st_size
    start = size - PAGE if access == "later row" else PAGE  # the first rows can be read, or none
    with path.open("r+b") as file:
        file.seek(start)
        file.write(NONSENSE * (size - start))
    db.connection = sqlite3.connect(path, isolation_level=None)
    try:
        assert db.damaged is None
        with pytest.raises(sqlite3.DatabaseError) as failed:
            if access == "write":
                with db.transaction():
                    db.execute("INSERT INTO item VALUES (1)")
            else:
                db.query("SELECT body FROM item")

        assert cannot_write(failed.value) == "damaged" and db.damaged is failed.value
    finally:
        db.connection.close()
