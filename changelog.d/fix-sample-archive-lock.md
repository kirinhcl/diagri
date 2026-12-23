### Added

- A warning when another program has kept the archive database locked for a minute, so that new
  readings are waiting. It closes by itself once they are archived.

### Fixed

- While another program holds the archive database, copying readings and checking the backups no
  longer hold up the protection rules or a running pump's switch-off. The readings are archived
  as soon as the database is free; none is lost or stored twice.
