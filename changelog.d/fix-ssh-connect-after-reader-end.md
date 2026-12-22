### Fixed

- When the session with an SSH edge breaks right after the edge answers the connect request, the
  server now treats it as a failed connect and tries again. Before, it could show the device as
  connected for about 15 seconds while every command timed out. Pump-offs the edge sent by itself
  are still reported on the next connect.
