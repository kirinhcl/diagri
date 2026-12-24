### Fixed

- When the service cannot start because the disk is full or read-only, or a database is damaged or
  locked, it now switches the pump off once if its records show that the pump may still be on.
  Before, a pump left on by a crash or a power cut stayed on until someone came. The log says what
  was done, and the next good start switches the pump off once more. Nothing is sent when the
  records cannot show that this computer controls the device; check the pump on site then.
