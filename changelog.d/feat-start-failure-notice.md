### Added

- When the service cannot start because the disk is full or read-only, or a database is damaged or
  locked, every configured notification channel now gets one critical message after a minute of
  failed starts. It names the cause and asks to check the pump and the tents on site. Before, the
  service was restarted every few seconds and only the log said so. A channel that does not accept
  the message is tried again at growing intervals for up to 7 days. Where the computer has no place
  left to note that a message was sent, as on a Mac with a full disk, none is sent and the log says
  so.
