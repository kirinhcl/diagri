### Fixed

- With device control off, control records that become unreadable while DiAGRI runs no longer switch
  the pump off every 30 seconds, which also cleared a timer set on the controller's panel. A pump
  that reads on, a pump lock that is already set and a pump action without a known result still
  switch it off. With device control on nothing changes.
