### Fixed

- Freezing or inspecting the data of a long stage, or publishing a report about it, no longer holds
  up the protection rules, and a watering that runs meanwhile ends on time. Before, a stage of 60
  days could stop both for many seconds.
- A correction entered while a snapshot is being written marks that snapshot invalid. If the round
  is aborted or a holdout that covers its data is registered meanwhile, no snapshot is made.
