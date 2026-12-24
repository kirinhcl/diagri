### Fixed

- After a long time in which the control records could not be written, switching the pump off no
  longer holds up the rest of DiAGRI for up to half a second: many waiting records are tried
  together about once in a tick, not again before every single write.
- Events that waited in the spare file of the control records keep the order in which they
  happened, also after a crash. Before, an older event could come after a newer one, which could
  hide the evidence that the pump was confirmed off.
