### Added

- The run health has a new check, `control_write`. It fails when the control records could not be
  written for 60 seconds, and the external heartbeat then reports a failure.

### Changed

- While the database of alerts is locked by another program, critical alerts are sent at once
  instead of after the lock. Milder ones are still sent after it.
- `alert_write` now counts every reason why alerts cannot be stored, not only a lock.
- A failing step of the service, or a control ledger that cannot be written, that comes back within
  30 minutes with the same cause and error message opens the earlier alert again and sends no new
  message. Another error in the same step, and all other alerts, such as those about the pump, are
  sent every time, as before.

### Fixed

- With a full disk, or a database of alerts that is read-only, damaged or on a failing disk, alerts
  now show on the workbench, and each critical one is sent once on every channel. Before, nobody was
  told. Everything is stored with its own times once the database can be written.
- A damaged database of alerts no longer stops the list of alerts or makes other steps fail.
