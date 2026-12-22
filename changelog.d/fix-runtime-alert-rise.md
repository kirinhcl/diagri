### Fixed

- An alert that gets worse only for a moment, for example critical and then resolved within
  seconds, is now sent on every notification channel when DiAGRI's main program raised it. Before,
  a rise that was over before the next check was not sent.
- When the message already queued for an alert does not begin with its severity, so that DiAGRI
  cannot tell whether the alert got worse, the log now says so once instead of nothing.
