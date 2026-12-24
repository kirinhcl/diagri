### Changed

- A stage whose takeover, stop, abort, pause or run-sheet switch was cut off halfway, for example
  because another program held the control records, now pauses after about two seconds and says why.
  Before, it stayed "running" without being able to write to the device. A refused hand-back returns to
  manual control by itself.

### Fixed

- After such an interruption, a start, resume or takeover can be pressed again within a tick or two.
  Before, it was refused until a restart.
- Care that a refused or overtaken takeover switched off in a running or paused stage comes back by
  itself.
- A device test that could not put the earlier settings back yet says so, and the system puts them
  back once the control records are free. Before, it answered that nothing was sent.
