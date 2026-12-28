### Fixed

- After the server's clock was set back, a tent whose stages have ended is cared for by the rules of
  the stage that was started last. Before, an earlier stage with a later start time could take over
  its light and other care.
- After the server's clock was set back, a tent with a stage under way no longer counts as idle
  because an earlier, released stage has a later start time.
