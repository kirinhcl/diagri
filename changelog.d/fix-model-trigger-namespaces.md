### Fixed

- A model role can no longer create a task under an id the system keeps for its own tasks: the
  follow-up that reports a delegated task's outcome, a stage's daily and end audits, and a goal a
  person sends. Before, a model that used such an id first could make that follow-up or audit
  silently disappear.
