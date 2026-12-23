### Fixed

- The planning model is no longer offered a new stage while a round waits for the operator's choice
  after a stop or a withdrawn approval. Until now it could draft one, and the run sheet was refused.
- Once a stage of a round has been stopped, the planning model is no longer given a protocol stage name
  for the round's next run sheet. Until now the name could be that of the wrong stage.
