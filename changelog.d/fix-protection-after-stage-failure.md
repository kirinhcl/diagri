### Fixed

- The protection rules, the interlock's pump-off and the pump watchdog still act when DiAGRI cannot
  read the current stage or the idle levels, for example on an error in the workflow database.
  Before, such a failure held them back for as long as it lasted. Until the read works again, the run
  sheet, care rules and idle levels write nothing, as before, and the critical alert for the failing
  step stays open. Protection still needs the approved safety configuration to be readable.
- One failing protection rule, or a report to the stage that fails, no longer keeps the other
  protection rules from acting in the same tick. A protection level whose failure could not be
  reported is sent again after 30 seconds instead of on every tick, and is then reported again.
