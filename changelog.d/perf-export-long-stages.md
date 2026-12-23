### Fixed

- Downloading the results of a round or a project no longer holds up the control loop or fills the
  memory when a stage lasted weeks. The tables are now written to temporary files one sample at a
  time, so a large download needs a few gigabytes of free disk space while it is prepared. The
  `export-dataset` command works the same way. The files themselves are unchanged.
