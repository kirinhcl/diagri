### Fixed

- When the disk is full, the alert and the log say so. Before, they showed an unrelated message
  about a rollback.
- After a write that failed because of the disk, the rest of the same group of changes is no
  longer stored on its own: either the whole group is stored or none of it.
- A group of changes that fails at the moment it is stored no longer blocks later writes to that
  database until a restart.
