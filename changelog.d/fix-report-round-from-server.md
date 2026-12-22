### Fixed

- A round report takes the round of each experiment from the server's records. Before, the
  model's own label decided which treatment the measurements counted for, so swapped labels
  could turn a reported effect around. A report that states another round is now refused.
- A report is now also refused when the server cannot tell which treatment the data belongs to:
  when one experiment has stages in several rounds, or when the protocol version assigns no
  treatment to the round (for example a new version that repeats the first rounds' table after
  those rounds have already run). Such data could be reported before, under a guessed round.
