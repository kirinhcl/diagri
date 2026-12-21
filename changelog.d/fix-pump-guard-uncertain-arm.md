### Fixed

- When the server's request to hold an irrigation's pump-off reaches the SSH edge but no answer
  comes back (a timeout, a broken pipe, an unreadable answer, or the session ending first), the
  irrigation is still refused, and the server now keeps that pump-off on record instead of
  treating it as never stored. The edge sends it when its session ends; while the session lasts, the next confirmed
  pump-off, or a later irrigation whose pump-off is confirmed, asks the edge to drop it.
