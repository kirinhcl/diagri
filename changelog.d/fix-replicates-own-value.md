### Fixed

- A report now counts a round as a replicate of the control or of the treatment only if that side
  has a value of the primary endpoint of its own from that round. Before, a plan with several
  complete blocks in one round and a second round in which one side was planned but not measured
  counted two replicates, so its report could be labelled confirmatory. It is now labelled
  descriptive. Effects and p-values are calculated as before, and reports already published keep
  their label.
