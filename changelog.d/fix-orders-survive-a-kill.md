### Fixed

- A pause, stop, takeover or abort is no longer forgotten when the service is killed while the
  order waits for the device's answer. Before, the stage could resume by itself after the restart
  and write to the device again. Now it stays paused, an alert and the stage's history name the
  order that was not carried out, and you give it again or resume the stage.
- A stage no longer resumes by itself while such an order is still waiting for the device.
