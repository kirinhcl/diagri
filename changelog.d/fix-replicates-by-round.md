### Fixed

- A replicate is now a round in which a treatment ran, whatever the number of tents. Before, two
  tents of a treatment in the same round counted as two replicates, so the design check passed an
  experiment of a single round, and its report could be labelled confirmatory. Such a design now
  gets the finding "Too few replicates", and its report is labelled descriptive. Protocols already
  saved keep running and can still be reported. Experiments in one tent are counted as before.
