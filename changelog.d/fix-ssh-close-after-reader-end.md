### Fixed

- When the server can no longer read what an SSH edge answers, closing that session no longer
  waits 12 seconds for an answer that cannot arrive, so the server reconnects sooner. The edge is
  still told to stop, it still sends the pump-off it holds, and the stop still counts as not
  confirmed.
