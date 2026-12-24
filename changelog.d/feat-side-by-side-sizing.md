### Changed

- For tents side by side, the guided setup counts rounds from the spread of one tent per treatment,
  and says so on the page. Several tents per treatment in a round do not reduce the number of
  rounds. A comparison of two groups now needs slightly more rounds, and never fewer than 6, the
  fewest that can lead to a conclusion.
- The scale editor's estimate follows the same rule as the draft. It says which standard deviation
  to enter for the chosen layout, and allows up to 200 rounds for tents side by side instead of
  stopping at 100. Setups and protocols already saved are not counted again.

### Fixed

- The scale editor can estimate the size of an experiment whose target effect is a decrease.
  Before, it refused a target effect below zero.
