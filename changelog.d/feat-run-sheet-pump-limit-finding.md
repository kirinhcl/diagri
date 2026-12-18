### Changed

- The run sheet review now points out a planned watering that runs the pump longer than the
  device allows in one go (`max_pump_seconds`), and such a run sheet cannot be approved. Before,
  it was approved and the watering was refused only when it was due.
- Changing `max_pump_seconds` now means a stage approved before goes on only after an operator
  confirms a renewed approval.
