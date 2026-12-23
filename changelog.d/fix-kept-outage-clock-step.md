### Fixed

- A link outage during failing checks is no longer mistaken for one from before the running stage
  when the computer's clock was wrong at the time the stage started and was corrected before the
  checks worked again. If DiAGRI cannot tell which came first, the outage counts for the stage,
  which is paused if the outage affects it.
