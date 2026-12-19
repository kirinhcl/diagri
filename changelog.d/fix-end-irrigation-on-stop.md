### Changed

- When the server stops, no new irrigation starts until it runs again; a request to start
  one is refused with the reason that the server is stopping.

### Fixed

- Stopping the server, also with a forced second Ctrl-C, ends a running irrigation at once,
  and the stop waits up to 12 seconds for its pump-off before the connection to the device
  closes. A pump-off that is not confirmed in that time is still covered by the interlock
  and by the edge's own pump-off. Before,
  the pump-off of an irrigation started from the workbench could be cut short, and a long
  irrigation from the device panel kept the pump on past the stop.
- A cancelled irrigation request (a closed browser, a stopping server) no longer cuts the
  pump-off short: the irrigation ends early and its pump-off is completed and confirmed.
