### Fixed

- A link outage that begins and ends while DiAGRI's checks are failing, for example on a database
  error, is no longer forgotten. Once the checks work again, the running stage is paused if the
  outage affects it, as after any other outage; before, it carried on as if nothing had happened.
  Several such outages are judged together, by the total time the link was down, and an outage that
  was over before a stage started does not pause that stage.
- An outage whose handling fails, for example because the pause cannot be saved, is handled again at
  the next check instead of being lost.
