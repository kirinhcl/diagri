### Fixed

- A stage that had reached its end when the recovery number was raised (a restore from backup,
  a new host) runs its full duration after it is approved and started again. Before, it carried
  out its end actions on the first check after the start and ended within seconds.
