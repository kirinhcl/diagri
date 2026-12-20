### Fixed

- When the server stops while an irrigation is still handing its pump-off to the SSH edge,
  the shutdown now waits until that irrigation's edge guard has ended before the device link
  closes. If the edge cannot drop the pump-off, or the request is cancelled meanwhile, the
  pump-off stays on record and the edge sends it when its session ends; it can only switch the
  pump off.
- An irrigation request cancelled while the edge is storing or dropping its pump-off no longer
  leaves a pump-off on the edge that DiAGRI has lost track of; the next confirmed pump-off
  removes it.
