### Fixed

- An alert that was saved is now always passed on to be notified. Before, if reading the alert
  back from the database failed right after it was saved, its notification could be lost even
  though the alert itself was stored.
