### Changed

- While the outcome of a compute job is unknown, submitting exactly the same work again is refused, so it is not computed twice.
- Settling a finished attempt whose cleanup or cancel failed repeats only that step. The Compute page offers it as **Clean up again**, and says before a settlement that the job's directory on the cluster is deleted.

### Fixed

- A compute job the cluster no longer lists is no longer counted as failed, and its files are no longer deleted. The attempt stays open, keeps its reservation and is shown as stuck until the job is listed again or an administrator settles it.
- The results of a job that was seen to complete can be fetched, and its directory cleaned up, after the job has left the cluster's list.
- Fetched results are recorded before the directory on the cluster is deleted. A cleanup that fails no longer undoes the fetch; the leftover directory is shown.
- Results nobody has fetched for an hour are shown as stuck.
