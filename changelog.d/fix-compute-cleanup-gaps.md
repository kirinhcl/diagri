### Changed

- A failed compute job whose files nobody has fetched for an hour is shown as stuck, and an administrator can clean up its directory on the cluster. The confirmation says that files not fetched yet are deleted.
- A cancelled compute job whose state on the cluster is not known is shown as stuck until an administrator cleans it up.

### Fixed

- A second fetch of the same compute results is refused while one is running, so it can no longer damage the files of the first.
- A settlement that is cut off half way stays listed and can be finished; the attempt is charged once.
- A compute job that reaches the cluster after its attempt was settled or cancelled is stopped, or stays listed when that did not work or the cluster does not show the job.
- A job that is missing from the cluster's list is shown with the time it was first missed, not the time of the last look.
- The error of a compute attempt no longer says that a cleanup failed after a later one worked, and no longer grows with every try.
