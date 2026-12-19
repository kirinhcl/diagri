### Fixed

- Approving safety limits now refuses a set in which two or more protection rules set the same
  channel to different levels, naming the channel and the rules. Before, such a set was approved
  and the device could keep switching that channel between the levels. Sets approved earlier
  still load and protect as before.
