### Added

- A warning, `database_locked`, opens when another program has held the AI roles' records for a
  minute. It closes by itself once they are free.

### Changed

- While another program holds the AI roles' records, setting a model budget, freezing an analysis
  script and submitting a goal fail at once instead of waiting up to 5 seconds. Do it again once
  the records are free. A goal that failed this way leaves no task behind.

### Fixed

- When another program locks the AI roles' records, protection rules and the pump's switch-off are
  no longer held up by a model at work. Before, each record it had to write could stop them for
  about 5 seconds.
- A model's answer, its cost and the records of its tools are no longer lost when such a lock comes
  right after the answer: they are stored once the records are free, each once and in order. The
  same holds for the end of a model task, the result of a confirmatory analysis and the cost of an
  AI setup draft.
- No model task starts while its records or the task list are locked. It is tried again half a
  minute later, without an alert.
