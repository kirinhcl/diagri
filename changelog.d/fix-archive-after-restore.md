### Fixed

- After a restore from an older backup, an action that the archive has as possibly sent is no
  longer followed there by a record that says it was never sent.
- An unknown result that was settled and archived before the restore keeps that settlement. A
  later one, made when the device may long have been changed, no longer replaces it.
- When a request id is used again after a restore, the record of the second action also reaches
  the archive when the archive was busy or the program stopped at that moment.
- After the database of received readings was lost, emptied or replaced by an older copy, new
  readings are archived at once and none twice. Before, archiving stopped with an alert until the
  new file was longer than the lost one, which could take months.
- The alert that the data source went back is no longer raised. One that is still open closes by
  itself once all waiting readings are archived.
