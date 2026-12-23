### Fixed

- The planning model is no longer offered a new stage while a round waits for the operator's choice
  after a stop or a withdrawn approval. Until now it could draft one, and the run sheet was refused.
- When a stopped stage is redone, the planning model is told the name of that stage. Until now it was
  given the name of the protocol's next stage, or none.
