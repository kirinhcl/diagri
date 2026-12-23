### Fixed

- While the pump interlock stays on only because an old connection is not confirmed stopped, a
  confirmed pump-off is now repeated every 30 seconds instead of every second. It is still sent
  at once when the pump shows as on, its state is missing or older than 5 seconds, a pump-off was
  not confirmed, or the connection was lost and came back.
