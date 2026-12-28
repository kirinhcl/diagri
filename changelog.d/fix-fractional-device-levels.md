### Fixed

- A new protocol is refused when a treatment gives a level the device cannot be set to, such as a
  light level of 70.5: device levels are whole numbers. Before, 70.5 was compared as 70, and a
  report could count a round at 70 as run to plan. Hours a day may still be a fraction.
- Under a protocol saved earlier with such a level, a run sheet at 70 now gets a finding, which
  does not hold up the stage, and a new report counts the round as a deviation from the plan when
  the device's readings show that channel. Findings and reports show the level as 70.5.
