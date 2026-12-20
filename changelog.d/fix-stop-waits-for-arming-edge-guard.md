### Fixed

- When the server stops while an irrigation is still handing its pump-off to the SSH edge,
  the shutdown now waits until that pump-off has been taken back from the edge before the
  device link closes.
- An irrigation request cancelled while the edge is storing or dropping its pump-off no longer
  leaves a pump-off on the edge that DiAGRI has lost track of; the next confirmed pump-off
  removes it.
