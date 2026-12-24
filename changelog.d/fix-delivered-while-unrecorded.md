### Fixed

- The run health no longer reports a notification as undelivered when its channel accepted it but that could not be saved yet, for example because the disk is full. A worse message that follows it is timed from when it was queued, not from the earlier message.
