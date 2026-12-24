### Added

- A critical alert says when another program has held the workflow records for a minute. It closes
  by itself once they are free.

### Changed

- While another program holds a database, what a person does in the workbench is refused at once,
  and the page says why, instead of waiting up to five seconds or failing with a server error.
  Press again once the records are free. Switching the pump off still works for whoever is signed
  in; signing in does not.

### Fixed

- A workflow database held by another program no longer stops protection and the pump's switch-off
  for about five seconds at a time.
- An unexpected watering, and a pump-off the edge device sent by itself, are no longer missing from
  the stage's records when they happen during such a lock. They are stored afterwards, once, with
  the time they happened.
- The AI's draft in the guided setup is no longer lost when another program holds the workflow
  records just as it arrives: it appears once they are free. While they are held no new draft is
  started, so none is paid for in vain.
- A research report asked for while another program holds the records no longer uses up the one
  confirmatory reading of the held-out data. It is refused first, and the next try can still be
  confirmatory.
- Freezing a round's data waits for the records and then moves the round on, instead of leaving a
  snapshot behind and the round where it was.
- A stage still pauses when an alert rule asks for it, or a channel stops taking writes, during such
  a lock: it pauses as soon as the lock is over. A stage already paused for an outage does not
  resume by itself when such an alert came meanwhile.
