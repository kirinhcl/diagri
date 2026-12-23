### Changed

- A stage can be approved and started only while its round is in stage review and no stopped stage
  waits for your choice. The next stage is therefore approved after the one before it has ended.
- A round takes one run sheet for each stage it has left. To change one, file a higher version for
  the same stage. Drafts beyond that from before this version stay and can be stopped.
- While a stage of a round is running, paused, under manual control or in its recovery check, the
  round waits for it: redo, next, data verification, freezing the round's data and publishing its
  report are refused until the stage has ended or you stop it. No stage is stopped for you, and
  aborting the round still works.
- Redo is refused once every stage of the round is done; choose data verification instead.

### Fixed

- A stage could start after its round had moved on. Once the round was delivered, nothing followed
  that stage's run sheet any more, and it kept every other stage off the device. A stage that is
  under way is now always followed, whatever became of its round. If such a stage is left over from
  an earlier version, the restart of this update puts it in its recovery check, then pauses it (one
  under manual control stays so). While it is paused its care rules run again, so they may set the
  light and air, and the inbox shows it. It does not resume by itself: resume it or stop it. If it
  stays paused past its longest wait, its run sheet decides whether it stops. Its round is over, so
  once it has stopped, by you or by that wait, its care ends too and the light and air stay at
  their last levels.
- When a start is refused or fails while the stage before it hands over, the care of that earlier
  stage comes back.
- Two stages of different rounds started at the same moment can no longer both be under way on one
  device.
- Aborting a round while one of its stages is just starting or resuming no longer leaves the device
  blocked for every other stage until a restart.
