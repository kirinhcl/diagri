### Added

- When a stopped stage waits for your choice, the confirmation says which stage the next new run
  sheet will be for, after a redo and after going on to the next stage.

### Changed

- Going on to the next stage skips only the stage the round asks about. Any other stopped stage
  is done again. A choice sent from a page that asked about another stopped stage is refused;
  aborting the round always works.
- In a result export, the folder and the README name each stage by its place in the protocol and
  its growth phase, and the README says which run sheet of the round it was.

### Fixed

- A stage that was stopped and done again keeps its name on the round page, the stage page, the
  inbox and the environment page, and in result exports. Before, it and every stage after it were
  shown as later growth phases. The planner is told the right stage again too.
- In rounds from before this version, a stage whose place cannot be proven from the records is
  shown as "stage not recorded" instead of under a name that may be wrong.
