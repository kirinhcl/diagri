### Fixed

- After a long time in which the control records could not be written, switching the pump off no
  longer holds up the rest of DiAGRI for up to half a second. When more than 500 records wait and
  cannot be added to the control records, they are tried again about a second later, not before
  every single write. The pump's interlock can then clear about a second later than before.
- Events that waited in the spare file of the control records keep the order in which they
  happened, also after a crash. Before, an older event could come after a newer one, which could
  hide the evidence that the pump was confirmed off.
