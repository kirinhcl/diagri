### Fixed

- When the server refuses a sign-in, a confirmation of the password, a new account or a new
  password because an entry is missing or malformed, its answer no longer repeats what was
  typed. It still names the entry and the rule it broke.
- The server no longer answers requests addressed to `testserver`, a name only its own tests use.
- An access token with characters outside plain ASCII is refused as not signed in, instead of
  causing a server error.
