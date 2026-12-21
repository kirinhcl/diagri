### Fixed

- A malformed answer from an SSH edge (valid text that is not a proper reply, or a sensor
  packet without its data) is now handled like an unreadable one: the server logs it once,
  ends the session, and keeps a pump-off the edge may hold on record, instead of stopping
  its reader on an unlogged error.
