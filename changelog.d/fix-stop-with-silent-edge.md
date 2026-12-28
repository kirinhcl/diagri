### Changed

- When the server stops while a write to the device is on its way, it waits up to 12 seconds
  for the write and its read-back, after any pump-off. Before, such a write was recorded as
  unknown although the device may have taken it.

### Fixed

- When the edge computer does not answer, stopping the server no longer takes longer than the
  30 seconds the system allows: the connection to the edge is cut off in time, and the log
  says when the edge did not confirm that it stopped writing. Before, the server could be
  killed in the middle of its stop.
