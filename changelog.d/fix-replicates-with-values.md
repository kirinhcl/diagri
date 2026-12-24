### Fixed

- A report now counts replicates only from the blocks its analysis uses: those with a value of the
  primary endpoint for both the control and the treatment. Before, a round also counted for a
  treatment that had no value in it, and a failed round and its make-up round counted as two
  replicates, so a report with a single complete block could be labelled confirmatory. It is now
  labelled descriptive. Effects and p-values are calculated as before, and reports already
  published keep their label.
