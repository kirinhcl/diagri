### Added

- `actions.csv` has a new last column, `supersedes_created_at`: when the action that `supersedes`
  refers to was created. It is filled in when exactly one action in the dataset used that request id
  and was created no later. It sees only the snapshot's own actions, so after a restore from a
  backup it can belong to another action.
- When a snapshot lacks action records, its manifest also gives the time each of those actions was
  created, in `actions_not_archived_keys`.

### Changed

- `table_schema_version` in `croissant.json` is now 3. In `actions.csv`, `request_id` and
  `created_at` together name a row; `request_id` alone can occur twice.

### Fixed

- After a restore from an older backup a request id can be used a second time. `actions.csv` then
  showed only the second action, and a confirmed watering and its measured time were missing. Both
  actions now have a row. Snapshots frozen before are unchanged and hold the records of both:
  export them again to get the missing rows.
- The daily report lists both protection writes when a request id was used twice on one day.
- After two restores, the archive no longer gets an outdated record of the first action behind the
  records of the second one.
