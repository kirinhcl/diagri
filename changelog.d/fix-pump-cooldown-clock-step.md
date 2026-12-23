### Fixed

- The rest the pump takes between two waterings keeps its real length when the computer's clock is
  corrected. Before, a clock set forward could let the plants be watered twice in a row, and a
  clock set back could refuse planned watering for hours. If the clock was set back while DiAGRI
  was not running, the pump rests once more for the full time after the start.
