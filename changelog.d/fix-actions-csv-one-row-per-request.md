### Fixed

- In an exported dataset, `actions.csv` now has one row for each request, with the last state it
  had reached when the snapshot was frozen. Before, a request was repeated once for every state it
  went through, so exporting the same snapshot again gives fewer rows, and lower `notes_dropped`
  and `other_triggers` counts. In a dataset exported earlier, do not count the rows of
  `actions.csv` as requests: export the snapshot again. The snapshots themselves are unchanged.
