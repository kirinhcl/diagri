### Fixed

- A pump-off from the interlock or the watchdog while the device is disconnected now also
  cancels every irrigation that was accepted but had not switched the pump on yet; such an
  irrigation is recorded as void instead of failing later for lack of a connection.
