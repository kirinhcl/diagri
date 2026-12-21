### Fixed

- `growbridge catalog fold` writes the catalog and its lock file together or not at all: if
  writing either one fails or is interrupted, both stay as they were. In the rare case that
  putting the catalog back fails too, the message says the two files are out of step.
- A file or database error during `growbridge catalog fold` is shown as
  `catalog fold refused: <reason>` with exit status 1 instead of a crash.
- `growbridge catalog fold` prints the reminder about defining fields only when it folded an
  entry.
