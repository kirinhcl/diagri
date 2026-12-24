### Added

- A warning, `database_locked`, opens when another program has held the compute records for a
  minute. It closes by itself once they are free.

### Changed

- While another program holds the compute records, recording a project balance, setting a task's
  compute budget and settling a job fail at once instead of waiting up to 5 seconds. Do it again
  once the records are free.
- A compute job whose submit was cut off, for example by a restart, blocks the same work of the
  same task until the cluster has been asked about it. Before, the same job could be sent twice.

### Fixed

- When another program locks the compute records, protection rules and the pump's switch-off are no
  longer held up by a compute job that is submitted or checked. Before, each record could stop them
  for about 5 seconds.
- A job the cluster has just accepted is no longer lost from the records when such a lock comes, and
  is not submitted a second time: its number is recorded once the records are free. The same holds
  for a cancelled job and for fetched results. A job's files on the cluster are still deleted only
  after its results are recorded, or when an operator settles it.
- The regular check of compute jobs waits for the records to be free, without an alert about a
  failed step.
