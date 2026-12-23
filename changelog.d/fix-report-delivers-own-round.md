### Fixed

- A report can only deliver a round that at least one of its own data snapshots belongs to.
  Before, a report on round 1 could mark round 2 as delivered. Such a report is now refused and
  nothing is published. A report that compares several rounds can still deliver any one of them.
