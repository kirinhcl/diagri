### Fixed

- Aborting a round just before the service stops is no longer lost while the abort waits for the
  device's last answer. Before, the stage could go on by itself after the restart.
