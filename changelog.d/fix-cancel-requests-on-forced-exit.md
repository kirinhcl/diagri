### Fixed

- When a stop of the service is forced (a second Ctrl-C or stop signal while it is finishing
  open requests), a watering run someone started by hand is now cancelled at once, so its pump
  is switched off before the connection to the device closes, even when the run had longer to
  go than the stop waits.
