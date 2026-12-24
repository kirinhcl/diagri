### Changed

- A notification that is not delivered within 7 days of being queued is given up: it is not sent any more, it no longer makes the run health fail, and the service log says so once. After an update, notifications that are already older than that are given up instead of being sent all at once.
- A notification whose delivery stays uncertain is repeated only every 6 hours after 20 attempts, because it may have arrived.

### Fixed

- An alert is no longer lost when its channel is down for longer than about nine hours. DiAGRI keeps trying for 7 days, at least every 30 minutes while the channel certainly did not take the message.
- A clock that is set back no longer holds up notifications that wait to be sent again.
