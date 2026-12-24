### Fixed

- A new protocol is refused when a treatment gives a word or an empty value, such as `high`, for a
  factor the device applies. A number typed with extra zeros, such as `70.0`, counts as text too.
  Before, nothing checked such a value, and a report could still call the result confirmatory.
- Under a protocol saved earlier with such a value, filing a run sheet now gives a finding, which
  does not hold up the stage, and a new report counts the round as a deviation from the plan when
  the device's readings show that channel.
- The guided setup names the treatments step when a level is not a number, and an AI draft with
  such a level comes back without its treatments, with the reason.
