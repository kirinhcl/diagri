"""CSV cell format and writer: UTF-8, LF, sorted rows, UTC times, empty field for none."""

from __future__ import annotations

import csv
import io
import math
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import TextIO

from growbridge.dataset.schema import DataType, Table


def format_time(seconds: float) -> str:
    stamp = datetime.fromtimestamp(seconds, UTC).isoformat(timespec="milliseconds")
    return stamp.replace("+00:00", "Z")


def format_cell(value: object, data_type: DataType) -> str:
    if value is None:
        return ""
    if data_type == "Boolean":
        return "true" if value else "false"
    if data_type == "Integer":
        return str(int(value))  # type: ignore[call-overload]
    if data_type in ("Float", "DateTime"):
        number = float(value)  # type: ignore[arg-type]
        if not math.isfinite(number):
            return ""
        return format_time(number) if data_type == "DateTime" else repr(number)
    return repr(value) if isinstance(value, float) else str(value)


class TableWriter:
    """Writes a table to ``out``, a text stream that translates no newlines: the header, then
    each batch of rows sorted. A table given in several batches needs them in its own order."""

    def __init__(self, table: Table, out: TextIO) -> None:
        self._table = table
        self._known = {column.name for column in table.columns}
        self._writer = csv.writer(out, lineterminator="\n")
        self._writer.writerow([column.name for column in table.columns])

    def _order(self, row: Mapping[str, object]) -> list[tuple[bool, object]]:
        return [(row.get(key) is not None, row.get(key)) for key in self._table.sort_key]

    def write(self, rows: Iterable[Mapping[str, object]]) -> None:
        batch = list(rows)
        for row in batch:
            unknown = set(row) - self._known
            if unknown:
                raise ValueError(f"{self._table.file}: unknown columns {sorted(unknown)}")
        columns = self._table.columns
        for row in sorted(batch, key=self._order):
            self._writer.writerow(format_cell(row.get(c.name), c.data_type) for c in columns)


def write_csv(table: Table, rows: Iterable[Mapping[str, object]]) -> bytes:
    out = io.StringIO()
    TableWriter(table, out).write(rows)
    return out.getvalue().encode("utf-8")
