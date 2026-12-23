### Changed

- A daily report that could not be made is tried again after five minutes instead of every second.
  Its alert stays open until the report is made.

### Fixed

- Making the daily report, or starting a run of a model role, no longer holds up the protection
  rules, and a watering that runs meanwhile ends on time. Before, each could stop both for about a
  second, and the reports missed during a longer outage for several seconds.
- A daily report is saved together with its notifications: a failure between the two can no longer
  leave a report that nobody is sent.
