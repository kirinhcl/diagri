### Fixed

- The restore steps in the troubleshooting guide now say to leave a sound collection file
  (`growbridge.sqlite3`) in place. As they stood, following them could throw away the readings
  received since the backup. They also say what to do when only that file is lost (restore nothing)
  and which files to copy to a new machine, and they agree with the backup page.
- The console no longer tells you to stop when an old alert says that the data source went back:
  the waiting readings are added to the archive by themselves.
- The design check for too few repeats now speaks of rounds: every treatment has to run in at least
  two rounds, and more tents in the same round do not count as repeats.
