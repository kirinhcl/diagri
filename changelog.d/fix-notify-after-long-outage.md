### Changed

- A notification that is not delivered within 7 days of being queued is given up: it is not sent any more, it no longer makes the run health fail, and the service log says so once. After an update, notifications that are already older than that are given up instead of being sent all at once.
- A notification whose delivery stays uncertain is repeated only every 6 hours after 20 attempts, because it may have arrived.

### Fixed

- An alert is no longer lost when its channel is down for longer than about nine hours. DiAGRI keeps trying for 7 days, at least every 30 minutes while the channel certainly did not take the message.
- An alert that gets worse while its earlier message has waited for more than a day is tried for 7 days of its own.
- An email counts as certainly not sent when the mail server cannot be reached or the login fails. Until now it counted as uncertain unless the server refused the login.
- Notifications that wait on a channel that is down no longer hold up those on another channel, and a new notification is tried before old ones are repeated.
- A Telegram message that some chats accepted and others refused counts as uncertain, not as certainly not sent, so the working chats get it again less often.
- A clock that is set back no longer holds up notifications that wait to be sent again.
