### Fixed

- The server refuses a request whose content is larger than 1 MiB before reading it all in,
  so an oversized request can no longer use up the server's memory. The limit is set with
  `max_request_body_bytes`; turning the pump off and handing devices back are never affected.
