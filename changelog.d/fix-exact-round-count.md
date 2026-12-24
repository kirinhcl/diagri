### Changed

- The scale editor's hint for a series says which standard deviation to enter for the chosen method:
  of the difference between two treatments in the same block, or of one treatment from round to round.

### Fixed

- The estimated number of blocks or rounds now gives the chance of a conclusion it promises. Small
  experiments were counted too short: with 6 blocks the chance could be about 60 % instead of 80 %.
  Many small estimates grow, usually by one block; none gets smaller.
- A comparison of two groups in a series is counted in blocks, like tents side by side, and never
  below 6, the fewest that can lead to a conclusion. Before, it could suggest 2 to 5, which never
  could. Setups and protocols already saved are not counted again.
