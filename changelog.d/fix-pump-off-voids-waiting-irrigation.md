### Fixed

- A pump-off (by hand, from the pump-off interlock or from the pump watchdog) or a protection
  write that comes while an irrigation is still waiting to switch the pump on now cancels that
  irrigation: it is recorded as not run and never switches the pump on afterwards.
