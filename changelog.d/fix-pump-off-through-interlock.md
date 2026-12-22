### Fixed

- "Pump off" now works while the pump interlock is set, for an operator who has taken over the
  stage or has the devices by hand. Before, it was refused exactly when the pump was not confirmed
  off. It is also no longer refused because an old connection is not confirmed stopped, an earlier
  command has an unknown result or the readings are stale. The interlock stays set, also when this
  pump-off is confirmed, and everything else it blocks stays blocked. Once a stage has moved to the
  recovery check, its takeover has ended and "Pump off" is still refused there.
