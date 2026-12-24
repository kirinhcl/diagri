### Added

- An exported dataset, and the data folders of a result export, have a new table `stages.csv`: for
  every stage the rows refer to, its place in the protocol, the name the protocol gives it, such as
  a growth phase, and whether it is the stage the snapshot froze. In rounds from before DiAGRI
  recorded the place, the place and name can be empty; they are never estimated.
- `actions.csv` has a new last column, `stage_id`: the stage each request was made for.
- `croissant.json` gives the version of the tables as `table_schema_version`, starting at 2.
  Datasets exported earlier are unchanged: export the snapshot again to get the stages.
- Stage names are exported exactly as typed in the protocol. Do not put the names of people or
  places in them, and look at `stages.csv` before you publish a dataset.
