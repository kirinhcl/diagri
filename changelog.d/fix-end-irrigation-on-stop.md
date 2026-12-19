### Changed

- When the server stops, no new irrigation starts until it runs again; a request to start
  one is refused with the reason that the server is stopping.

### Fixed

- Stopping the server, also with a forced second Ctrl-C, ends a running irrigation at once
  and switches the pump off, confirmed, before the connection to the device closes. Before,
  the pump-off of an irrigation started from the workbench could be cut short, and a long
  irrigation from the device panel kept the pump on past the stop.
- A cancelled irrigation request (a closed browser, a stopping server) no longer cuts the
  pump-off short: the irrigation ends early and its pump-off is completed and confirmed.
