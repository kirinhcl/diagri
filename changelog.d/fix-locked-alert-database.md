### Added

- The run health has a new check, `alert_write`. It fails when alerts could not be stored for 10
  minutes, and the external heartbeat then reports a failure.

### Fixed

- When another program locks the database of alerts, protection rules and the pump's switch-off are
  no longer held up. Before, every alert that had to be written could stop them for about 5 seconds.
- Alerts raised, made worse or closed meanwhile wait in memory and show on the workbench at once.
  They are stored and sent once the database is free, each once and with the time it happened.
  Those still waiting when the service crashes are lost. Marking an alert as read fails until the
  database is free.
