### Fixed

- When the server itself fails while handling a sensor packet from an SSH edge, the log now says
  so, with the details of the error, instead of blaming an unreadable answer from the edge or
  saying nothing. The session still ends, and a pump-off the edge may hold always stays on record.
