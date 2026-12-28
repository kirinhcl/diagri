### Added

- The stage page says whether a paused stage may resume by itself or waits for a person. While it
  may resume by itself, a new button, "Keep paused", keeps it paused until a person resumes it.

### Fixed

- Pausing a stage that an outage, stale readings or a restart had already paused now holds, also
  after another restart. Before, the answer was "paused", but the stage still resumed by itself
  and wrote to the device again.
- A pause, stop or takeover given at the very moment an outage pauses the stage is now carried
  out. Before, it was refused and the stage could later resume by itself.
