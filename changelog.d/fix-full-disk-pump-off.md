### Added

- A critical alert, `ledger_unwritable`, opens at once when the control records cannot be written,
  and closes by itself once they can. With a full disk the alert itself may not be stored until
  there is space.
- A warning, `spare_ledger`, opens when the spare file of the control records cannot be read at a
  start.

### Changed

- After a crash or a power cut DiAGRI locks the pump at the next start and switches it off once
  more. The lock ends as soon as that is confirmed, and stages resume by themselves as before. The
  first start after this update does the same once. With device control off nothing is sent; the
  next start with it on does it then.
- The spare file of the control records, `control_late.sqlite3`, keeps 16 MB of the disk free for
  itself.

### Fixed

- The pump can be switched off, by an operator, the interlock or the watchdog, when the control
  records cannot be written because the disk is full or the file is read-only or damaged. Before,
  nothing was sent. Protection rules act too while a record of it can be kept; every other device
  action is refused with the reason.
- A pump run that could not start because its start could not be recorded no longer makes the next
  one wait for the pump's cooldown.
