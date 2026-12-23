### Fixed

- "Pump off" in the device panel now works in every state: without taking the devices by hand, while
  a stage runs, is paused or waits in the recovery check, and during a device test. Before, it was
  refused whenever the operator had not taken over. It still needs a live connection and a service
  that has finished starting. The greenhouse's holder and administrators may use it, and it never
  asks for the password. The panel always shows the button, says what came of each press and keeps
  that line when it is refreshed.
- The stage page has "Switch the pump off" in every state of the stage, also in the recovery check
  and after the stage has ended. Before, it was there only during a takeover. It asks first, and
  the result is listed under "Results of your actions".
- The same pump-off is available as `POST /wb/pump/off`. It changes no stage and records the name of
  the operator.
- An automatic watering that is due and has not started when an operator presses "Pump off" stays
  off, also when it was still waiting for the connection, a reading or the next check, and after a
  restart. The system does not try it again and records it as not run; a person may still make it
  up where that is allowed. Watering scheduled for later still runs: pause the stage to prevent it.
- An automatic watering no longer starts after its two-hour window when the window ends while the
  device is being read. It is recorded as not run.
- A "Pump off" that gets no answer no longer blocks the next press: after three seconds at most the
  next one is sent. The page says while a pump-off is being sent, and a late answer to an earlier
  press never replaces the result of a newer one.
- An operator's pump-off that was sent but not confirmed is no longer left unattended: it now sets
  the pump interlock, with or without a stage, and DiAGRI repeats the pump-off until one is
  confirmed. If that succeeds on the next attempt, a running stage goes on with its schedule.
