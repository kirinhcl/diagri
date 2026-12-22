### Fixed

- The protection rules still act when the pump interlock's own step fails, for example on a
  database error. Before, such a failure held them back for as long as it lasted. The step is tried
  again on the next tick, about a second later. Until it works, the run sheet, care rules and idle
  levels write nothing, as before, and the critical alert for the failing step stays open.
