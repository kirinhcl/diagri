### Fixed

- When the service stops while a round abort, a choice after a stopped stage, a change of hand
  control, a write by hand or a device test is still going on, and that order then fails or is cut
  off, the service log now says so once and names the order. Before, the failure could leave no
  trace.
