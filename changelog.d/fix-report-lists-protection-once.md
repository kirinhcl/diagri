### Fixed

- The daily report lists each write of a protection rule once. Before, a single write appeared up to
  four times, once for every state it went through.
- A protection write that did not set the level no longer reads in the daily report as if it had:
  its line ends with `(not set)`, with `(not confirmed)` when the device did not show the level or
  the result is unknown, or with `(confirmed later)` when only a later reading showed the level.
