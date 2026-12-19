### Fixed

- When a stage leaves a cut-off watering's recovery check before the edge has reported its
  pump-off, it no longer sends a "stage waiting" alert that closes again a moment later. The
  alert now comes only if the stage is still paused after the next automatic check.
