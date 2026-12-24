### Added

- A critical alert, `database_locked`, opens when another program has held the control records for a
  minute. It closes by itself once they are free.

### Changed

- While another program holds the control records, every device action other than a pump-off or
  protection is refused at once with the reason, and nothing is sent. Before, a short lock was
  waited out for up to 5 seconds.

### Fixed

- The pump can be switched off, and protection rules act, while another program holds the control
  records. Before, neither was sent. What was sent meanwhile is recorded in a spare file,
  `control_late.sqlite3`, and added to the control records afterwards.
- Taking devices over by hand no longer leaves an idle greenhouse without its idle levels when the
  take-over is refused or cancelled.
- A pump run whose start cannot be recorded no longer hides the real error behind another one.
