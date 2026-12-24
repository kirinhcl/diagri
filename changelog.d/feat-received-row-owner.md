### Changed

- The device and the stage are stored with every reading when it is received. Readings that were
  not yet archived when this version first starts have neither: they are kept, but as those of an
  unknown device, and belong to no experiment.
- After a stage has ended, readings belong to it until its round is delivered or aborted or another
  stage starts. The stage that was started last counts, whatever the clock says, and never an
  earlier one.

### Fixed

- A reading that is archived late goes to the stage that was under way when it was received, also
  when that stage has ended since, the clock was set back or the service was restarted. Before, it
  could be left out of its experiment or be added to the next one.
- After a change to another device and back, the readings of one device are no longer archived as
  the other's.
- When the database of received readings was lost and starts again, its readings are all archived
  once it is longer than the lost one was, and none is deleted before that. Before, the first ones
  were left out. Those that an earlier version left out and that are still there are added too.
  Two cases are not noticed: when the loss happened under an earlier version and an older copy of
  the database was put back, or another device was used first, some readings can still be left out
  and deleted when they are old; and after an older copy was put back and the clock was set back, a
  new reading can be taken for an archived one of the same number and time.
