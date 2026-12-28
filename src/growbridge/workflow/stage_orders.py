"""An operator's orders to take writing away (pause, stop, takeover, abort), noted before they wait.

Such an order hands the write right back first and is saved in the stage only once the last action
on its way is answered. If the process is killed in between, the stage still says that it runs, and
after the restart it would resume by itself. The note tells the next process otherwise: the stage
waits for a person, who sees which order was not carried out and gives it again or resumes.

A note only keeps the automatic resume out. It grants, withdraws and triggers nothing, the system
never carries the order out for the person, and an order that cannot be noted goes on all the same.
Every later order to take writing away that waits before it is saved belongs inside ``given`` too.
"""

import logging
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Literal

from growbridge.archive.clock import Clock
from growbridge.archive.db import Database

NAMESPACE = "stage_orders"
STEPS = (
    "CREATE TABLE so_orders(id INTEGER PRIMARY KEY AUTOINCREMENT, stage_id TEXT NOT NULL,"
    " order_name TEXT NOT NULL, operator TEXT NOT NULL, at REAL NOT NULL)",
    "CREATE INDEX so_orders_stage ON so_orders(stage_id)",
)

OrderName = Literal["pause", "stop", "takeover", "abort"]
log = logging.getLogger(__name__)


@dataclass(frozen=True, eq=False)  # two orders are never the same one
class _UnderWay:
    stages: tuple[str, ...]
    rows: tuple[int, ...]  # their notes; none when they could not be stored


class StageOrders:
    def __init__(self, db: Database, clock: Clock):
        self.db = db
        self.clock = clock
        self._given: tuple[_UnderWay, ...] = ()  # the orders this process is carrying out
        db.migrate(NAMESPACE, STEPS)

    @contextmanager
    def given(self, stages: Collection[str], order: OrderName, operator: str) -> Iterator[None]:
        """Around an order, from before its first wait until it is saved; every check that may
        refuse it at once comes before. Nothing here waits or raises.

        A refused or failed order takes its notes back. A cancelled one leaves them: the process
        is ending, and nobody was told that the order failed. So does one that was carried out:
        its stage no longer resumes by itself, and they are cleared once it runs again."""
        under_way = _UnderWay(tuple(stages), self._note(stages, order, operator))
        self._given = (*self._given, under_way)
        try:
            yield
        except Exception:
            self._take_back(under_way, order)
            raise
        finally:
            self._given = tuple(one for one in self._given if one is not under_way)

    def under_way(self, stage_id: str) -> bool:
        """Whether this process is carrying out an order for the stage."""
        return any(stage_id in one.stages for one in self._given)

    def left_open(self, stage_id: str) -> bool:
        """Whether the stage has a note that no order under way here will settle: the system must
        not resume it."""
        return bool(self._left(stage_id))

    def unfinished(self, stage_id: str, history: Sequence[Mapping[str, Any]]) -> str | None:
        """The last order noted, unless ``history`` shows that it was carried out: a pause or
        takeover that was saved keeps its note until the stage runs again."""
        left = self._left(stage_id)
        if not left:
            return None
        name, at = left[-1]["order_name"], left[-1]["at"]
        done = any(row["event"] == name and row["at"] >= at for row in history)
        return None if done else name

    def clear(self, stage_id: str) -> None:
        """In the transaction that brings the stage to running: a person has decided. The notes of
        orders still under way here stay."""
        self._remove([row["id"] for row in self._left(stage_id)])

    # --- the table -----------------------------------------------------------------------------

    def _note(self, stages: Collection[str], order: str, operator: str) -> tuple[int, ...]:
        try:
            return self._add(stages, order, operator)
        except Exception:
            log.exception("the %s is carried out without a note: it could not be stored", order)
            return ()

    def _take_back(self, under_way: _UnderWay, order: str) -> None:
        try:
            self._remove(under_way.rows)
        except Exception:
            log.exception("the note of a refused %s stays: its stage waits for a person", order)

    def _add(self, stages: Collection[str], order: str, operator: str) -> tuple[int, ...]:
        if not stages:
            return ()
        sql = "INSERT INTO so_orders(stage_id, order_name, operator, at) VALUES (?, ?, ?, ?)"
        now = self.clock.now()
        with self.db.transaction():
            added = [self.db.execute(sql, (stage, order, operator, now)) for stage in stages]
            return tuple(cursor.lastrowid for cursor in added if cursor.lastrowid is not None)

    def _remove(self, rows: Collection[int]) -> None:
        if not rows:
            return
        with self.db.transaction():
            for row in rows:
                self.db.execute("DELETE FROM so_orders WHERE id = ?", (row,))

    def _left(self, stage_id: str) -> list[Any]:
        sql = "SELECT id, order_name, at FROM so_orders WHERE stage_id = ? ORDER BY id"
        mine = {row for one in self._given for row in one.rows}
        return [row for row in self.db.query(sql, (stage_id,)) if row["id"] not in mine]
