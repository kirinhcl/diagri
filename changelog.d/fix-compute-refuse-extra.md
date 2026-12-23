### Fixed

- A compute job template that uses the Slurm option `--extra` is refused when DiAGRI starts, with
  a message that names the option. Slurm 22.05 and older read it as `--extra-node-info`, so the
  job could use more CPU hours than were charged to its task's budget.
