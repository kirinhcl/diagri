### Fixed

- After a restore from an older backup, an action that the archive has as possibly sent is no
  longer followed there by a record that says it was never sent.
- An unknown result that was settled and archived before the restore keeps that settlement. A
  later one, made when the device may long have been changed, no longer replaces it.
- When a request id is used again after a restore, the record of the second action also reaches
  the archive when the archive was busy or the program stopped at that moment.
