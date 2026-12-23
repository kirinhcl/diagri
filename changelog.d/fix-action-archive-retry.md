### Added

- A warning when records of device actions could not be written to the archive, and one when the
  archive refuses a record. They close by themselves once the records are there.
- A data snapshot frozen while action records were missing names them in its manifest, and a
  report based on it says so among its limitations. Both also say when the archive could not be
  read, so that more records may be missing than are named.

### Fixed

- A record of a device action that does not reach the archive is written again until it does.
  After each start the whole control ledger is compared with the archive, so records lost
  earlier are added too.
- After a restore from an older backup, an action that the archive has as confirmed is no longer
  followed there by a record that says it was never sent or that its result is unknown, also
  when that unknown result is settled later. A watering keeps the time it really ran.
- While another program holds the archive database, device commands, the protection rules' and an
  operator's pump-off among them, no longer wait for it.
