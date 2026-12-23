"""A copy of a dataset table that a spreadsheet opens safely.

A text cell that a spreadsheet would read as a formula (``=``, ``+``, ``-``, ``@``, a tab or a
carriage return first) gets a leading ``'``. Number, time and boolean columns stay as they are,
so ``-3.5`` is still a number. The file starts with a UTF-8 BOM so Excel reads it as UTF-8.
"""

from __future__ import annotations

import csv
from pathlib import Path

from growbridge.archive.ids import CHUNK_BYTES
from growbridge.dataset.schema import table

BOM = "﻿"
FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r")


def _safe(cell: str) -> str:
    return "'" + cell if cell.startswith(FORMULA_STARTS) else cell


def spreadsheet_copy(file: str, source: Path, target: Path) -> None:
    """Write the copy of ``source``, the dataset table ``file``, to ``target``, row by row."""
    text = [c.data_type == "Text" for c in table(file).columns]
    options = {"encoding": "utf-8", "newline": "", "buffering": CHUNK_BYTES}
    with open(source, **options) as data, open(target, "w", **options) as out:
        rows = csv.reader(data)
        out.write(BOM)
        writer = csv.writer(out, lineterminator="\n")  # the dialect of dataset.csvfmt.write_csv
        writer.writerow(next(rows))
        for row in rows:
            writer.writerow(
                _safe(cell) if is_text else cell for cell, is_text in zip(row, text, strict=True)
            )
