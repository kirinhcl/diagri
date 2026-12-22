### Fixed

- An open alert that gets worse, for example from warning to critical, is now sent again on every
  notification channel, once for each higher severity it reaches. Before, only its first message
  was sent. After the update, an alert that is still open and got worse earlier without a message
  is sent once at its present severity.
