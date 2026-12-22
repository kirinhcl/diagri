### Fixed

- Checking a large frozen snapshot no longer holds up the protection rules and the pump limits.
  They keep running during the check when the researcher freezes data, analyses it or publishes a
  report, and when a report is opened in the workbench. Writing a new snapshot of a long stage,
  before it is checked, can still pause them for a moment.
- A correction, or the end of the task or round, that arrives during such a check is taken into
  account: the report is not published, and the round does not move on.
