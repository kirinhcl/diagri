### Fixed

- A frozen snapshot can be reported, analysed and exported when one of its texts holds a Unicode
  line or paragraph separator, or a "next line" character, as text pasted from another program
  may. Before, the record was cut in two at that character and the whole snapshot was refused.
  Model traces with such a character can be shown and replayed too. Snapshots and traces already
  written need no change.
