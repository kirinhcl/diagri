### Fixed

- When the SSH edge is asked to hold an irrigation's pump-off and its answer never comes back
  (a timeout or a link error), the irrigation is still refused, and the server now keeps that
  pump-off on record: the next confirmed pump-off or the end of the next irrigation asks the
  edge to drop it.
