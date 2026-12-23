### Fixed

- When another program locks the database of received readings, or its disk is full, DiAGRI keeps
  its connection to the device, and the device's answers still reach the commands that wait for
  them, a pump switch-off's included. Before, a lock of a few seconds could end the connection,
  and the service might not recover until it was restarted.
- Readings received meanwhile are no longer lost. They wait in memory and are stored once the
  database is free, in the order received and with the time they were received. Up to 50,000 can
  wait. Those still waiting when the service stops or crashes are lost; at a normal stop the log
  says which.
