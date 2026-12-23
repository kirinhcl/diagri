### Fixed

- A compute job template is refused when DiAGRI starts if its job could use more CPU hours than
  its `max_cpu_hours`, if Slurm would not read its time limit, or if it uses a Slurm option whose
  cost cannot be worked out from the script, such as a job array. Options that affect the cost
  must be written in one of a few plain forms, such as `--nodes=1-4` or `--time=01:30:00`. A
  script with a line that starts with `#PBS` or `#BSUB` is refused too, because Slurm also takes
  options from those. The message names the file and what is wrong. Before, such a job could use
  more than was charged to its task's budget. GPU use is still not counted.
