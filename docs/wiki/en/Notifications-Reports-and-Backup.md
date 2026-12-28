# Notifications, daily reports and backup

[简体中文](../zh-CN/Notifications-Reports-and-Backup.md)

This page is for an operator who sets up what the daemon sends out and what it saves: the daily report time, the notification channels and their credentials, the heartbeat to an outside monitor, and the database backups, including how to restore one.

> **Not verified.** Delivery through Telegram and email, and the heartbeat to an outside service, have been tested with fake transports only. No message has been sent to a real service. See [Status and known limitations](Status-and-Known-Limitations.md).

## What exists today

| Feature | Configured with | State |
| --- | --- | --- |
| Daily report | `report_time`, `report_timezone` in the configuration file | Made by `serve` while a stage governs the device. |
| Telegram channel | Environment variables | Built by `serve` when its variables are set. |
| Email channel | Environment variables | Built by `serve` when its variables are set. |
| Heartbeat to an outside monitor | Environment variables | Built by `serve` when both URLs are set; one alone stops the start. |
| Database backups | `backup_dir`, `backup_interval_seconds` | Run by `serve` when `backup_dir` is set. |

Every change on this page takes effect when `serve` starts. Configuration fields are described in the [Configuration reference](Configuration-Reference.md).

## Set the daily report time

1. Stop the daemon.
2. Set the two fields in the configuration file:

   ```toml
   report_time = "08:00"
   report_timezone = "Europe/Helsinki"
   ```

   `report_time` is `HH:MM` in 24-hour form. `report_timezone` is an IANA zone name. The defaults are `08:00` and `UTC`.
3. Start `serve`.

What happens then ([`runtime_report.py`](../../../src/growbridge/runtime_report.py), `daily_report`, and [`observer/report.py`](../../../src/growbridge/observer/report.py)):

- Once the local time has passed `report_time`, the report for yesterday's local date is made. It is made only while a stage governs the device: from the first stage start of a round until that round is delivered or aborted.
- After downtime, every missed day is reported, oldest first, up to the seven most recent days.
- The report has the time-weighted mean of each reading, the data coverage with its gaps, the protective actions and the manual interventions of that day, and a "Frozen readings" section that lists each period of that day in which a sensor kept reporting the same value (for example `temp stuck at 24 from 08:00 to 10:05`, or `(still frozen)` if it has not ended; `(no longer checked)` is added when the period ended because the sensor was taken off the check, not because the reading moved; `(close reason unrecorded)` marks a period closed before the reason was kept, which must not be read as a recovery), so you know which stretches of data are suspect. At most five periods are listed, periods that are still frozen first and then by start time; a last line `and N more (temp, co2)` names the sensors of the periods left out. Times are in the report timezone; a time outside that day also shows its date, and a time that cannot be shown reads "unknown time". No model writes any part of it. The runtime passes no ranges, crop observations or to-do items, so those parts are empty.
- The "Protective actions" section lists every write of a protection rule on the day it was requested, as rule, channel and level, for example `protect:overheat-light-off: light -> 0`. A line with no ending means that the write's own read-back confirmed the level. Otherwise the line has one of three endings:
  - `(not set)`: the write was voided, never sent or rejected by the device. It changed nothing on the device.
  - `(not confirmed)`: the write may have changed something, but it is not proven that the level was set. The device showed another level or the wrong mode, only one of the two steps of a light behind a switched outlet was done, or the result is unknown or missing from the archive.
  - `(confirmed later)`: the result was unknown at first, and a later reading showed the level. It does not prove that this write caused it.
- Repeated protection writes share a line. When writes of one rule on one channel follow each other with the same level and the same ending, the line adds their number and the times of the first and the last, for example `protect:overheat-light-off: light -> 0 (not confirmed), 120 writes, first at 14:02, last at 15:01`. A write of the same rule and channel with another level or ending, a confirmed one included, starts a new line; writes of other rules in between do not. The times do not mean that the level held from the first to the last. A line without a number is one write, so no write is left out of the count. The lines stand in the order of their first write, by the order of the archive and not by the clock: if the clock was set back, the last time can be earlier than the first. That can also happen on the day summer time ends.
- The report has a daily light integral (DLI) line only when the device measured PPFD that day. It is never estimated from the light's level. When PPFD was measured for only part of the day, the line says `partial sum` and for what share of the day; the unmeasured time adds nothing to the sum, so the true value can be higher. Frozen readings still count in the means and in the DLI: compare them with the "Frozen readings" section.
- It is saved once per project and date in the table `observer_reports` of `observer.sqlite3`, and queued on every notification channel in the same step: either both happen or neither.
- It is made in the background, so the protection rules and the pump limits go on meanwhile. A report that fails, or takes longer than 300 seconds in all, raises an alert of kind `tick_step` with the key `report` and is tried again after five minutes; the reports already made are kept, and the alert closes when the rest are made.

An unknown zone name is not caught when the file is loaded. It shows up later as an alert of kind `tick_step` with the key `report`.

There is **no route** to read a saved report. You see it only through a notification channel.

## Set up a notification channel

The channels are in [`observer/channels.py`](../../../src/growbridge/observer/channels.py). Their settings come only from the environment of `serve`, never from the configuration file. [`runtime.py`](../../../src/growbridge/runtime.py) (`default_channels`) builds a channel only when both of its required variables are set at start.

| Channel | Required | Optional |
| --- | --- | --- |
| Telegram | `GROWBRIDGE_TELEGRAM_TOKEN` (the bot token), `GROWBRIDGE_TELEGRAM_CHAT_IDS` (chat ids, separated by commas) | none |
| Email | `GROWBRIDGE_SMTP_HOST`, `GROWBRIDGE_EMAIL_TO` (addresses, separated by commas) | `GROWBRIDGE_SMTP_PORT` (default 587), `GROWBRIDGE_SMTP_USER`, `GROWBRIDGE_SMTP_PASSWORD`, `GROWBRIDGE_SMTP_FROM` |

1. Stop the daemon.
2. Set the variables in the environment that `serve` starts in:

   ```sh
   export GROWBRIDGE_TELEGRAM_TOKEN='YOUR_BOT_TOKEN'
   export GROWBRIDGE_TELEGRAM_CHAT_IDS='YOUR_CHAT_ID'
   ```

   The installers in `scripts/` write no environment into the background service, so for a service you have to add the variables to the service definition yourself. Not verified.
3. Start `serve`.

What the channels do:

- Telegram posts to the registered chat ids and has no code that reads incoming messages. Email uses STARTTLS and logs in only when `GROWBRIDGE_SMTP_USER` is set. The sender address is `GROWBRIDGE_SMTP_FROM`, or the user, or `growbridge@localhost`.
- Two kinds of message are sent: each alert as `[severity] message`, and each daily report as its full text. An alert is sent once, and once more each time it reaches a higher severity than was sent before (for example from `warning` to `critical`). Raising it again at the same or a lower severity sends nothing, also when it swings up and down, and neither does resolving it. If the milder message has not been delivered yet, the worse one replaces it and is tried from the start. An alert raised again after it was resolved is a new alert.
- A channel reports `accepted`, `unknown` or `failed`. Anything not accepted is tried again after 30 seconds, then with a doubling delay up to 30 minutes, until 7 days after it was queued ([`observer/outbox.py`](../../../src/growbridge/observer/outbox.py)). An `unknown` result means the message may have arrived, so you can get the same message more than once; after 20 attempts such a message is repeated only every 6 hours. Email reports `failed` when the connection, the server's greeting or the login fails, or when the server refuses the sender or every recipient; any other error once the sending has begun is `unknown`. Telegram reports `failed` only when the message certainly reached none of the chats; when some chats accepted it and others did not, the result is `unknown`, and a repeat goes only to the chats that have not accepted it. DiAGRI keeps who accepted a message in memory only, so after a restart the next repeat of a message that is still waiting goes to all chats once more. The channels take turns, so messages that wait on a channel that is down do not hold up the others. On one channel a message that was never tried goes first, then those with the fewest attempts; one send in four goes to a message that is more than 30 minutes overdue, if there is one. These numbers are constants in the code, not configuration. When a result cannot be saved, for example because the disk is full, DiAGRI remembers it until it can be: an accepted message is not sent again and does not count as undelivered, and the others keep to the same delays, unless DiAGRI restarts in the meantime, which can send a message once more.
- `tick_step` and `ledger_unwritable` are the exception: when the same failure (the same step or cause, and the same error message, as when the alert opened) comes back within 30 minutes after it was resolved, the old alert opens again. It waits to be read again on the workbench, but no message is sent, so a disk that comes and goes does not flood you. For a disk error, the name of the file it was met at does not count. When the same step fails with another error, that is a new alert with a message. All others, such as those about the pump and the run health, are new alerts, with a message, every time.
- While `observer.sqlite3` cannot be written, because another program holds it locked, the disk is full, the file is read-only or damaged, or the disk reports errors, new alerts wait in memory and show on the workbench. A critical one is sent from memory at once, to each channel once and with the usual retries, also when it was resolved in the meantime. A milder one is sent once the file can be written. Then everything is stored with the times it happened, and nothing is sent again. After a failure that is not a lock the file is tried again every 10 seconds at most. A damaged file is not written again until someone repairs it and restarts the service. At most 1,000 resolved alerts are kept in memory; an open alert is never dropped. A crash, or a stop while the file still cannot be written, loses the alerts that wait in memory; what is still wrong after the restart is raised again, which can send a message once more. At a stop the log names the lost alerts by kind and key, without their text, and says how many notifications are lost.

There is no command that sends a test message. To check delivery, read `GET /wb/alerts`: the alert `run_health` names `oldest_undelivered_alert` when a notification on a configured channel has stayed undelivered for 900 seconds. Alerts themselves can always be read there, with or without a channel.

### With no channel set

This is what `serve` does when neither channel is configured, checked on the simulated device:

1. No alert and no daily report is queued for sending. Alerts are still recorded, and daily reports are still saved.
2. The warning alert `notify_unconfigured` is raised at start. It is resolved the next time `serve` starts with a channel.
3. The run health is not affected: `oldest_undelivered_alert` counts only notifications queued for a channel that has a sender.
4. When you configure a channel later and restart, every alert that is still open is queued and sent on it. Alerts that were resolved in the meantime, and daily reports made in the meantime, are not sent.

The same holds when you remove a channel: a notification already queued for it stays `pending` and no longer counts for the run health, and the alerts that are still open are queued on the channels that remain.

There is no command that clears the queue. A notification that was not accepted within 7 days is given up: it is not sent any more, it no longer makes `oldest_undelivered_alert` fail, and the service log says so once, with the event id and the channel. This also holds for notifications that are already that old when DiAGRI starts, and for those of a removed channel. The alert itself stays on the workbench. If it gets worse later, the worse message is sent as a new one, with 7 days of its own. A worse message that replaces one still waiting also gets 7 days of its own when that one was queued more than a day ago; `oldest_undelivered_alert` then counts its 900 seconds from the start again. Otherwise it keeps the time the first one was queued.

The 7 days follow the host's clock. If that clock is moved ahead by 7 days or more and DiAGRI restarts, notifications queued before the restart and not delivered yet are given up, with the same log line.

### When the service cannot start

A service that cannot start because of its databases or their disk raises no alert and queues nothing. In DiAGRI mode (`auto_research` on) it sends one critical message itself on every configured channel ([`start_notice.py`](../../../src/growbridge/start_notice.py)): "DiAGRI cannot start (disk full). Protection, watering and the workbench are not running. ..."

- **When.** Once the starts have failed for 60 seconds, not at every restart. A good start ends the fault, and so do 10 minutes without a failed start: the next failure counts as a new fault, with 60 seconds and a message of its own. No message says that the fault is over.
- **Tried again.** A channel that does not accept the message is tried again by later failed starts, at the same intervals as other notifications, for up to 7 days. Chats that accepted it are left out.
- **What is noted.** A small file in `$XDG_RUNTIME_DIR`, `/dev/shm` or the temporary directory holds what was sent, without chat ids, addresses or text. Where it cannot be written, as on a Mac with a full disk, no message is sent and the log says so.
- **No message** is sent for a wrong configuration or a mistake in the program, or while another service holds `daemon.lock`.

## The heartbeat to an outside monitor

What is implemented, in [`observer/health.py`](../../../src/growbridge/observer/health.py) and [`observer/channels.py`](../../../src/growbridge/observer/channels.py):

- Two signals: a host heartbeat sent with every beat, and a run heartbeat sent only while the run health is good. When the run health is bad, a failure signal is sent instead and the run heartbeat stops.
- The runtime beats once every 60 seconds (`HEARTBEAT_SECONDS` in [`runtime_heartbeat.py`](../../../src/growbridge/runtime_heartbeat.py)), and at once when the run health turns good or bad. An outside monitor needs a grace period longer than 60 seconds.
- `HeartbeatChannel` requests a URL read from an environment variable for a heartbeat, and the same URL followed by `/fail` for a failure.
- A signal that cannot be delivered raises the alert `external_monitor` with the key `host` or `run`.

### How to configure it

`serve` reads two environment variables ([`runtime_heartbeat.py`](../../../src/growbridge/runtime_heartbeat.py), called from `_serve_auto_research` in [`cli.py`](../../../src/growbridge/cli.py)). Both hold a URL from your monitoring service, for example a Healthchecks.io ping URL:

| Variable | Signal |
| --- | --- |
| `GROWBRIDGE_HEARTBEAT_HOST_URL` | The host heartbeat. |
| `GROWBRIDGE_HEARTBEAT_RUN_URL` | The run heartbeat. A failure goes to the same URL followed by `/fail`. |

- **Both or neither.** With both set, `serve` sends the heartbeats. With only one set, `serve` refuses to start and says which variable is missing: watching half of the failures would look like monitoring while it is not. A blank value counts as not set.
- **Neither set.** No request is made. The runtime raises the standing warning alert `monitor_unconfigured` with the key `heartbeats`, and resolves it the next time `serve` starts with both variables.
- **The URLs are secrets.** They are read only from the environment, when a signal is sent. They appear in no log line, alert text, error message or `repr`. Request URLs are never logged: `serve` runs at INFO, and the HTTP library would log every request URL at that level, so [`logging_setup.py`](../../../src/growbridge/logging_setup.py) holds the `httpx` and `httpcore` loggers at WARNING. This also protects the Telegram bot token, which is part of the Bot API request path.
- Give the monitor a grace period of more than 60 seconds; the monitor's own phone alert is what tells you when a heartbeat stops.

Not verified: the heartbeat has only been tested against a fake HTTP client. No signal has been sent to a real monitoring service.

The run health itself is computed on every tick and is visible as the alert `run_health`. Its probes and limits:

| Probe | Fails when |
| --- | --- |
| `growbridge_response` | No packet from the device for 60 seconds. |
| `executor_evaluation` | No executor tick for 30 seconds. |
| `capture` | No sample for `stale_seconds`, or for the run sheet's `sampling.max_gap_seconds` while a stage governs the device. |
| `archive_write` | No write to the project archive for 600 seconds. |
| `control_write` | What waits for `control.sqlite3` could not be written for 60 seconds, for whatever reason, a lock included. |
| `alert_write` | Alerts, notifications or their results could not be stored in `observer.sqlite3` for 600 seconds, for whatever reason, counted from the first failure until everything that waited is stored. With a damaged file it fails until the service is restarted. |
| `oldest_undelivered_alert` | A notification on a configured channel has been undelivered for 900 seconds. |
| `offsite_backup` | The last backup is older than two backup intervals. Checked only when `backup_dir` is set. |

## Set up backups

1. Stop the daemon.
2. Set the fields:

   ```toml
   backup_dir = "/absolute/path/to/backup"
   backup_interval_seconds = 21600
   ```

   Use a directory on other media than the data directory. The code does not check that. The interval is at least 60 seconds; the default is 21600 (6 hours).
3. Start `serve`. The first backup starts on the first tick. After it, the directory holds twelve files: `control`, `workflow`, `archive`, `observer`, `compute` and `agents`, each as `<name>.sqlite3` and `<name>.sqlite3.manifest.json`.

How it works ([`runtime_backup.py`](../../../src/growbridge/runtime_backup.py), [`archive/backup.py`](../../../src/growbridge/archive/backup.py)):

- **How often.** A backup starts when the oldest of the six last-success times is older than the interval. It runs in the background and does not hold up the executor.
- **Consistency.** Each database is copied through a separate read-only connection inside one read transaction, so the copy is one consistent state and writers are not blocked.
- **Integrity.** The copy is checked with `PRAGMA integrity_check` before it replaces the previous backup. A failed copy or check leaves the previous backup in place. The manifest holds `sha256`, `size` and `created_at` (UTC seconds) of the file.
- **One generation.** Each backup replaces the one before. Keeping older copies is up to you.
- **Failure.** The alert `backup` is raised with the error, and the next attempt waits 300 seconds. With no `backup_dir`, the warning `backup_unconfigured` stays open.

**Not in the backup:** the bridge sample history `growbridge.sqlite3`, the spare control records `control_late.sqlite3`, the files under `archive/` in the data directory (data snapshot files), the files under `agent_work/` (research report files), the `host_id` file and the configuration file. The databases keep the records and digests of those files, not the files.

To check a backup by hand, compare the file with its manifest, for example with `shasum -a 256 /absolute/path/to/backup/control.sqlite3`. This uses a tool outside the product.

## Restore a backup

There is no restore command. The steps below are not covered by a test, apart from one that opens a backup file and finds the same records ([`tests/archive/test_archive_storage_backup.py`](../../../tests/archive/test_archive_storage_backup.py)).

**If only `growbridge.sqlite3` is lost or damaged, restore nothing.** Stop the daemon, move away together what is left of `growbridge.sqlite3` and its `-wal` and `-shm` files, and start `serve` again. Leave the six databases and the files whose names begin with `control_late` alone, and do not raise the recovery number. The service makes a new file, and new readings are archived at once. Only the readings that were not archived yet are lost. If you find the original file later, stop the service, exchange all three files together and keep the ones you take out; no archived reading is added twice.

In every other case:

1. Stop the daemon. If it still runs with the alert `ledger_unwritable` open, first follow the order in that row of the [Troubleshooting runbook](Troubleshooting-Runbook.md#other-alerts): a usable backup ready, the pump checked at the tent, and only then the stop. For a new machine, first do step 1 of "Restore from backup or a new write host" in the [Troubleshooting runbook](Troubleshooting-Runbook.md).
2. Check each backup file against its manifest. You do not need the backup when you move to a new machine and all six databases of the old one are sound (step 3).
3. Move the old `*.sqlite3` files of the six databases, and the `-wal` and `-shm` files next to them, out of the data directory. Copy the six backup files in, or on a new machine the old machine's own six databases if they are sound.

   Two more files are in no backup. `growbridge.sqlite3` holds the readings received since the backup, which are added to the archive after the start. `control_late.sqlite3` may hold the only record of a pump-off, of an unknown result or of the pump interlock. Each belongs together with the `-wal` and `-shm` files next to it, if they are there: a proper stop leaves none, a crash does.

   - **On the same machine**, move away only the files of the six databases and leave these two where they are. If `growbridge.sqlite3` is lost or damaged as well, move away together what is left of its three files. The readings from between the backup and the loss cannot be recovered then, unless you find the original file later (see above).
   - **On a new machine**, in every case first check at the tent that the pump is off. Then copy from the old machine's data directory once the old service is stopped and can no longer write, and before step 4: that command is the first to open the control records, and it takes over what `control_late.sqlite3` holds. Copy every file together with its `-wal` and `-shm` files, if they are there.
     - **The six databases:** if all six are sound, copy them instead of the backup files. They hold everything up to the stop, the backup only what there was when it was made. To find out, copy them to an empty folder and run `sqlite3 <file> "PRAGMA integrity_check"` on each copy (a tool outside the product); it must answer `ok`. If one is not sound, use the six backup files: never mix the two, since their records refer to each other.
     - **`control_late.sqlite3`:** copy it in either case.
     - **`growbridge.sqlite3`:** copy it only if it is sound. Leave a damaged one out, since it can keep the service from starting; a new file is made, and only the readings that were not archived yet are lost.

     Step 4 is needed with the old machine's own databases too.
4. Raise the recovery number:

   ```sh
   .venv/bin/growbridge recovery bump --reason "restored from backup"
   ```

5. Continue at step 4 of "Restore from backup or a new write host" in the [Troubleshooting runbook](Troubleshooting-Runbook.md): register a new machine, start `serve`, approve the safety configuration again and look at each stage.

**What a restore does to the recovery number.** Copying files back changes nothing: the restored control database carries the recovery number it had when the backup or the copy was made, and nothing detects that a restore happened. Step 4 is what makes the restore safe. The bump raises the number by one, revokes every write right, voids queued writes and every approval, moves each unfinished stage to `recovery_check`, and makes every earlier session and the earlier safety approval invalid. Why this is required is on [Control and safety model](Control-and-Safety-Model.md).

## See also

- [Enable DiAGRI](Enable-DiAGRI.md)
- [Troubleshooting runbook](Troubleshooting-Runbook.md)
- [Configuration reference](Configuration-Reference.md)
- [Data, archive and traceability](Data-Archive-and-Traceability.md)
- [Status and known limitations](Status-and-Known-Limitations.md)
