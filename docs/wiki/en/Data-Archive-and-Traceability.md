# Data, archive and traceability

[简体中文](../zh-CN/Data-Archive-and-Traceability.md)

This page is for anyone who has to trust, check or back up the data. It explains what DiAGRI records, where each record is kept, why raw records are never changed, and how a number in a report is traced back to the device reading behind it.

All of this has run on the simulated AC5 only. No real experiment has been archived with this code; see [Status and known limitations](Status-and-Known-Limitations.md). The design background is in sections 11.1 to 11.5 of the [architecture document](../../diagri-agent-architecture.zh-CN.md). This page describes what the code does today, and the last section lists where the two differ.

## What is recorded, and by whom

The record types are frozen models in [`archive/models.py`](../../../src/growbridge/archive/models.py). They are stored by the project archive, the `Archive` class in [`archive/store.py`](../../../src/growbridge/archive/store.py).

| Record | Model | Written by | Identifier |
| --- | --- | --- | --- |
| Sample | `SampleRecord` | The runtime's ingestion step, `SampleIngest.step` in [`runtime_ingest.py`](../../../src/growbridge/runtime_ingest.py), on every tick | `<device_id>:<rowid>` |
| Action | `ActionRecord` | The control service, through `RecordSink.append_action`. One row per state change | `request_id` and `created_at` |
| Manual measurement | `ManualMeasurement` | An operator, with `POST /wb/measurements` in [`workbench/api.py`](../../../src/growbridge/workbench/api.py) | `id` |
| Intervention | a table row, no model | The workflow service. `InterventionMirror` copies each one into the archive once | `intv_...` |
| Data snapshot | `Snapshot` | The researcher's `freeze_dataset` tool | `snap_...`, plus a version per experiment |
| Artifact | `Artifact` | `publish_research_report` in [`research/report.py`](../../../src/growbridge/research/report.py) | `artifact_...` |
| Evidence card | `EvidenceCard` | `POST /wb/evidence` (an operator), `POST /wb/rounds/{round_id}/evidence` (an operator, from a delivered round's report) or the literature agent's `propose_evidence_card` tool, all through `Archive.add_evidence` | `evidence_...` |
| Evidence source | `EvidenceEntry` | The same call, in the table `evidence_sources` | the card id |
| Evidence verification | `EvidenceVerification` | `POST /wb/evidence/{card_id}/verify`, or the operator's own entry, through `Archive.verify_evidence`, in the table `evidence_verifications` | the card id |

Three points are easy to miss:

- **A sample belongs to the stage under way when it was received.** The device and the stage are stored with every reading at that moment, and ingestion copies them. How late the sample is archived, a clock that was set back, a restart or a change of device make no difference. A stage counts from the moment its start is stored. After its end it still receives the samples until its round is delivered or aborted, its greenhouse is released or another stage starts. The stage started last counts, by the order of the starts and not by the clock, and never an earlier one, even if the earlier round is still open. A sample from outside that time is stored without an experiment, and so is one received while the stage could not be read.
- **The action ledger exists twice.** The control service keeps the working copy in its own database. The archive receives a copy of every state, so the history `pending`, `maybe_sent`, `confirmed` of one write can be read later.
- **An evidence card keeps who added it, and a verification is a record of its own.** The source is `operator:<name>`, or `model:literature` with the id of the task that proposed it (`model:planner` only on records from before the planner lost that tool). The card text is never edited. A verification (who, when, a note, and the operator's attestation that the value was calibrated locally) is appended in its own table, one per card, and the first one stays; a later attestation on an already verified card changes nothing. `Archive.evidence()` reports a card as verified exactly when that record exists, whatever the stored card says, so a model can never produce a verified card: the literature agent's tool stores every proposal unverified, and it accepts only the classes `paper` and `handbook`, never `local`, because only an operator can record a local measurement as evidence. The review of a run sheet gives an unverified card of any class, `local` included, the hint `unverified_source`. `calibrated` is derived the same way: for a card a model proposed it is true only when an operator's verification record attests it, so a model cannot claim calibration (the proposal tool has no such field, and the archive stores such a card uncalibrated); for a card an operator enters it is the value the operator entered. A card an operator enters is verified by that operator in the same step. Images are not recorded at all.
- **Relations between cards are records of their own, and a card's status is worked out when it is read.** A relation says that one card supersedes, contradicts or retracts another. It is appended to the table `evidence_relations` (namespace `evidence_ledger`, in `archive.sqlite3`); a review, a withdrawal and a round card's origin (round, report, snapshots, label) each have an append-only table of their own (`evidence_relation_reviews`, `evidence_relation_withdrawals`, `evidence_origins`). Nothing is edited: the first review and the first withdrawal of a relation stay, and a later one is refused. An operator's relation is confirmed in the same step. A model's (the planner's `propose_evidence_relation`) stays pending until an operator confirms it, and changes no card before that; a model cannot review or withdraw anything. The status of a card, `active`, `superseded`, `retracted` or `dependency_invalid`, is never stored. It is derived each time it is read, for a moment `as_of`: a relation counts from its confirmation (a confirmation at exactly `as_of` counts) until its withdrawal (a withdrawal at exactly `as_of` has ended it), so the same records always give the same status. `retracted` outranks `dependency_invalid`, which outranks `superseded`. A round card is a verified `local` card an operator made from a delivered round's report; it becomes `dependency_invalid` as soon as the report or one of the snapshots it rests on is invalidated by a correction, and it never becomes valid again: a new round is needed. A card supersedes another only inside one scope, and a round card is visible, and can be related, only in its own project. A model's reason stays in the project it was proposed in.
- **A guided setup is an append-only record of its own.** The [guide](Guided-Setup.md) keeps it in the namespace `guide` of `workflow.sqlite3`: a session row (project, operator, start time, language, seed) in `guide_sessions` and its numbered events in `guide_events`, each with the step, who and when. The events are `offered` (the options shown), `chosen` (the answer, its source `system`, `own` or `carried`, the option ids, and for a carried answer `carried_from`, the protocol id and version it came from), `reopened`, and `saved` (the protocol id, version and digest the session ended in, and `edited`, the fields where the saved version differs from what the choices make, or null when they no longer make a protocol). Nothing is updated or deleted, and the draft is worked out from the `chosen` events when it is read. The protocol itself is saved only by `POST /wb/protocols`, so its digest does not depend on the guide.
- **A tent calibration points at the raw samples and never changes them.** The namespace `calibration` of `workflow.sqlite3` keeps runs, steps, pump amounts, results and marks. Rows are only added; only a run's end is filled in. A step keeps its time window and a digest of the samples used, so anyone can work it out again from `archive.sqlite3`. A corrected amount is a new row, a new result is a new version, and whether a result is outdated is worked out when it is read. The tables exist only once the store is opened, which nothing does yet.
- **The note of an order under way is working state, not a record.** The namespace `stage_orders` of `workflow.sqlite3` holds one table, `so_orders`: the stage, the order (`pause`, `stop`, `takeover`, `abort`), the operator and the time. Its rows are deleted when the order is refused or the stage runs again. What stays is in the stage history: the order itself once it is carried out, or `unfinished_order` in the `recovery_exit` row when the process ended first.

## Where the data is kept

Everything is under `data_dir`. Each SQLite file has one owner, and other services reach the data only through that owner's methods. The file names come from `DATABASES` in [`runtime.py`](../../../src/growbridge/runtime.py). The reason for the split is record 7 in [Design decisions](Design-Decisions.md).

| File or folder | Owner | Contents |
| --- | --- | --- |
| `growbridge.sqlite3` | The base daemon, `Store` in [`store.py`](../../../src/growbridge/store.py) | Legacy `samples` (receive time and reading) and `operations`; `sample_owners` (the device and the stage of each sample) |
| `control.sqlite3` | Control service | Write host, write rights, action ledger, safety configuration, control events |
| `workflow.sqlite3` | Workflow service, `TaskBoard`, `Operators` | Projects, research protocols, rounds, run sheets, stages, approvals, research tasks, operator accounts and sessions |
| `archive.sqlite3` | Project archive | Samples, actions, measurements, evidence, artifacts, interventions, frozen-reading periods, the snapshot index and invalidations |
| `observer.sqlite3` | Observer and notifier | Alerts, the notification outbox, daily reports |
| `compute.sqlite3` | Compute service | Job attempts, budgets and balances |
| `agents.sqlite3` | Support for the model roles | Call budget, dispatch claims, frozen analysis scripts and confirmatory runs, the holdout registry |
| `archive/snapshots/<snapshot_id>/` | Project archive | The files of one data snapshot |
| `analysis/` | `ConfirmatoryRunner` | One folder per confirmatory run |
| `agent_work/` | Tools of the model roles | Exploratory runs under `local/`, report files under `reports/` |

## Why raw records are only appended

A result can be trusted only if it can be computed again from the same inputs. If a raw row could be edited, an old report would stop matching its data and nobody would notice. So raw records are added and never changed, and everything derived from them (snapshots, daily metrics, reports) can be rebuilt.

How [`archive/store.py`](../../../src/growbridge/archive/store.py) keeps the rule:

- **No update, no delete.** `Archive` has no method that changes or removes a record. `_insert_once` treats a repeat with identical content as nothing new, and raises an error when the same id arrives with different content.
- **A changed action is a new row.** Each state of a write is appended. Nothing is overwritten.
- **A correction is a new record.** A corrected manual measurement is a second `ManualMeasurement` whose `corrects` field names the first. `measurements()` returns the current values by default and all rows with `include_corrected=True`.
- **A correction flags what depended on the old value.** `mark_dependents_invalid` writes a row in `invalidations` for every snapshot that contains the corrected record and for every artifact built on those snapshots. `publish_research_report` refuses an invalidated snapshot.

Example: an operator records a canopy area of 12.5 for plant `p3` and later sees that it should have been 15.2. They post a second measurement with `corrects` set to the id of the first. Both rows stay in the archive. A snapshot frozen before the correction is flagged, no report can be published from it, and the researcher freezes a new version.

One limit: the rule lives in the `Archive` class. The database has no triggers, so it does not protect against a program that opens the file directly.

## How samples reach the archive

The base daemon writes every reading to its own table, as it did before the rest of DiAGRI existed. The archive copies the rows from there. The BLE path stays as it was, and the copy can stop and resume at any point. The code is [`archive/source.py`](../../../src/growbridge/archive/source.py) and `Archive.ingest`.

- **Cursor.** `LegacySampleSource.read_after` returns the rows whose `rowid` is above the archive's cursor. `ingest` stores a batch (500 rows, up to 10 batches per tick) and the new cursor in one transaction, so after a crash either both are there or neither. A replay adds nothing twice, because the record id is `<device_id>:<rowid>`. There is one cursor for the whole table: the rows of all devices are archived in one order, each under its own device. The table `ingest_cursor` holds it in the line `(whole file)`, next to a line for each device, which the program before this one reads.
- **Which file a cursor counts in.** `growbridge.sqlite3` is not in the backups, so after a loss it may be a new file that starts again at row 1, or an older copy that was put back. The program before this one went on from a device's cursor in such a file too, and left the rows below it out. So the archive uses only the line `(whole file)`, which only this program writes, and it counts only while two rows are in the archive, each with the same receive time: the row the line stands on (or it was deleted since) and the first row left in the file. If the line does not count, the archive goes on from the first row left, adds the rows that were left out and passes over those it has. When a row of a new file would get an id that a row of the lost file has, its receive time is added: `<device_id>:<rowid>@<received_at>`.
- **One pass after an update.** The program before this one did not write the line `(whole file)`, so after the first start of this version the archive goes through all rows still in the table once. The same happens when the line does not count, as after the file was replaced. Passing over 500 archived rows takes about 4 to 7 ms, and a tick takes 10 such batches: some hundred thousand rows take a minute or two (measured on an idle machine; a busy one takes longer). New readings are archived after that pass, so later than usual; they wait in the table and none is lost. After the pass the archive goes on from the line and does not read the old rows again.
- **What the cursor cannot tell.** After an older copy was put back and the clock was set back, a new row with the number and the receive time of an archived row is taken for that one.
- **Owner of a row.** `Bridge.packet` asks for the stage under way (`Bridge.stage_now`) when a reading arrives, after the device's answer is handed on. `Store` writes the reading into `samples` and its owner into `sample_owners` in one transaction, under the same row number. When the stage cannot be read, the owner says so (`stage_known = 0`) and nothing guesses it later; the archived sample then has no experiment. A row without an owner, as from before this table existed, is archived as `unknown:<rowid>`, without an experiment. The old rows and the samples archived before are not changed.
- **Locked receiving table.** The device's answer is handed to its command before the reading is stored. When `growbridge.sqlite3` cannot take a reading (another program holds its write lock, the disk is full, the file is damaged), the reading waits in memory with the time it was received and its owner. The store tries again at every new reading, every second while the device is connected and around every try to reconnect. Waiting readings are stored in the order received, up to 500 per transaction, and leave memory as soon as they are committed, so none is stored twice. At most 50,000 wait; after that new ones are not kept, and the log says how many and from when to when. A stop tries for up to a second to store what waits. What is left then, or is waiting at a crash, is lost.
- **Locked archive.** While another program holds the archive's write lock, ingestion does not wait for it, because the protection rules and the pump's switch-off share its event loop. The rows stay in the legacy table and the next tick tries again; the archive step queues no reading in memory, so a stop or a crash meanwhile loses nothing. After 60 seconds the warning `samples_waiting` opens; it closes at the first write that succeeds. Threads that write to the archive (a backup, a snapshot) let the event loop use the connection while they wait for the lock.
- **Time.** The legacy table only has the receive time. `captured_at` is therefore empty and the archive orders samples by `received_at`. The legacy table also has no quality flag and does not tell planned sampling from a status query, so every ingested sample is `ok` and `planned`.
- **Clock-unsynced samples.** The source notes when it first sees the clock unsynced and when it next sees it synced. Rows received in between get `clock_synced = false`. They are archived, but they do not count as trusted data (next section). A period that starts and ends while the process is down, or between two observations, is not seen.
- **Protected history.** Once the runtime has started, `Store.prune` deletes a legacy row only if it is older than `retention_days` and archived, whichever device it came from. The cursor is not trusted for this: before a deletion, once an hour, the rows from the first one left are looked up in the archive, up to 5,000 (about 40 ms on an idle machine), and nothing is deleted from the first missing one on. If the first 5,000 rows or more were received while the clock was ahead, nothing is deleted until they are older than `retention_days` too; nothing is lost by that. So rows that were left out behind archived ones, which the cursor does not notice, stay; once the rows before them are deleted they are the first ones left, and the archive adds them. The owner of a row goes with it. Nothing is deleted while the clock is unsynced, and never the newest row.
- **When the collection file starts again.** The legacy table does not use `AUTOINCREMENT`. A new file and an emptied table hand out row ids from 1 again, and an older copy goes on from a lower number. The archive tells such rows from archived ones by their number and their receive time together, so new readings are archived at the next tick, however short the file is, and none is added twice. Nobody has to do anything. The log says once that the file does not match the archive's progress; not at the first start after an update from a version without the line `(whole file)`, as there is nothing to compare with yet. If the original file is found later and put back, its archived rows are passed over and the others are added. Earlier versions stopped here with the alert `source_rewound` until the file was longer than the lost one. This version never raises it, and closes one that is still open as soon as no reading waits any more.
- **Sample ids are unique inside one archive only.** After the archive itself was restored from a backup, the records made since that backup no longer take up their ids, and a new reading can get the same one. To compare with a snapshot that was exported before the restore, use the id and the receive time together.

## How action records reach the archive

The control service keeps its own ledger (`control.sqlite3`) with one row per request: the present record. Every change of state is first written there and then copied to the archive as a new row, before the command goes to the device. The ledger is the truth; the copy is made by [`control/action_archive.py`](../../../src/growbridge/control/action_archive.py).

- **The copy never holds a command back.** It does not wait for a locked archive, and a copy that fails, for whatever reason, only leaves its request on a waiting list. While anything waits, new records join the list without trying the archive, so a protection write or a pump-off reaches the device at the same speed as always.
- **The tick completes it.** The step `actions` compares the ledger's record of each waiting request with the archive's last row for that action (the same `request_id` and `created_at`) and writes the ledger's present record when they differ. A record is never written twice, and an older state never lands behind a newer one. A state that a later one overtook before it was copied is not made up afterwards. The requests written late are named in the control event `actions_archived_late`.
- **Every start checks the whole ledger**, in the background and about 0.1 seconds per tick, and fills in what a crash or an earlier version left out. Snapshots frozen before that stay as they are; freeze a new version to get the complete actions. The comparison only reads, so it goes on while nothing can be written. An archive row that is further on than the ledger (after a restore from an older backup) is left alone. That holds too when the start, or the new recovery number, then closes the action in the restored ledger as void or unknown: the archive keeps the end it recorded. An unknown result that is settled afterwards, by a person, by a confirmed pump-off or by reading the device back, still does not say what happened. It is added after an archived result that is unknown and not yet settled, or still open, never after one that is known (confirmed, failed or void) or already settled. A restored ledger can take a request id that the archive has already. Its `created_at` then differs, so it counts as another action and its records are added. Each action is compared only with its own rows, also when a second restore brings the first one back.
- **A record the archive refuses** does not hold up the others. It is tried again when the action changes and after a restart.
- **Alerts.** `action_archive` opens with the key `waiting` when a copy failed and with the key `refused` while a record is refused; both close by themselves. See the [Troubleshooting runbook](Troubleshooting-Runbook.md).

A row written late stands after rows of later actions. To order the actions of different requests, use their times (`created_at`, `sent_at`, `confirmed_at`), not the order of the rows. Within one action the order of the rows is right. Rows with the same `request_id` and another `created_at` belong to another action.

## Frozen-reading periods

When a sensor's reading stops changing, the archive records it in the `frozen_marks` table. A period is two rows that are only ever added: an `opened` row (sensor, value, time of the first sample at that value) and, when the period ends, a `closed` row (time of the last frozen sample and a `reason`: `value_changed` when the sensor moved again, `no_longer_listed` when its threshold was removed from the safety configuration, `nothing_checked` when the safety configuration lists no sensors at all). Only the first reason means the probe recovered; a period closed for the other two reasons may still be stuck, so later data from that sensor is not vouched for. `frozen_periods()` returns the reason as `close_reason` (empty while the period is open and for rows written before the column existed). Neither row is edited, and closing the same period twice adds nothing. Raw samples are not touched. `open_frozen_periods()` returns the periods not yet closed, and `frozen_periods(start, end)` returns those overlapping a window. An open period overlaps every window that ends at or after its first sample. `sensor_points(since)` returns the sensor values of all samples since a time, across experiments, for the check that finds frozen readings. A time index on `samples` keeps that query fast.

## How a data snapshot is frozen and verified

An analysis must run on data that cannot move under it. `freeze()` in [`archive/snapshot.py`](../../../src/growbridge/archive/snapshot.py) writes the inputs of one analysis into a folder and records a fingerprint of every file.

1. **Refuse an untrusted clock.** While the clock is unsynced, `freeze()` raises `Denied("clock_unsynced")`.
2. **Take the window from the stage.** When the researcher calls `freeze_dataset`, the window runs from the stage's start to the moment it actually ended or was stopped (the executor ends a stage on the tick after its planned end); while it still runs, to start plus `duration_seconds`. Manual measurements count up to two hours after that end (`measurement_grace_seconds` in the manifest), so a value taken when the stage ends, such as a harvest weight, is kept; `inspect_stage_data` lists the measurements left outside. The sampling interval and the largest allowed gap come from the run sheet. The model cannot supply them ([`agents/handlers_researcher.py`](../../../src/growbridge/agents/handlers_researcher.py)).
3. **Split the samples.** A sample is trusted when it is `clock_synced`, its quality is `ok` and its source is `planned`. Trusted samples go to `samples.jsonl`. All others go to `samples_untrusted.jsonl`: they are kept for inspection and count for nothing.
4. **Write the other files.** `actions.jsonl`, `measurements.jsonl` and `interventions.jsonl` hold the records of the window. `frozen_periods.jsonl` lists the periods in which a sensor kept reporting exactly the same value that overlap the window (one that has not closed yet has `last_at`, `closed_at` and `close_reason` empty). A freeze by the researcher's `freeze_dataset` also writes `manual_tasks.jsonl`, the manual task occurrences the run sheet planned in the window, and `task_records.jsonl`, the operator's records of them (done or skipped, appended, the latest counts). Every line is one JSON object with sorted keys.
5. **Measure coverage by time, not by rows.** Two neighbouring trusted samples no further apart than the allowed gap cover the time between them. After a longer silence the earlier sample is credited one sampling interval and the rest is listed as a gap. A snapshot is `complete` when coverage is at least 0.9 (`DEFAULT_MIN_COVERAGE`).
6. **Write the manifest.** `manifest.json` holds the id, experiment, version, window, `measurement_grace_seconds`, coverage, `complete`, the gaps, `min_coverage`, `measurements_excluded`, `manual_tasks_judged_at` (when the snapshot holds manual tasks), `actions_not_archived` (only when there were any: the requests of the experiment whose latest action record the archive lacked when the data was frozen), `actions_not_archived_keys` (with it: the same actions, each as `request_id` and `created_at`, which is `null` when its record in the control ledger cannot be read; older snapshots do not have it), `actions_not_fully_compared` (only as `true`: the archive could not be read, so more may be missing than the list names), and `files`: the SHA-256 of each file, computed by `file_digest`. The archive stores a `Snapshot` row with the same list and with `manifest_sha256`, the digest of the manifest file itself.

A long stage takes many seconds to write, so `freeze_dataset` does it in three steps and the executor tick keeps running:

- **Complete the action records.** What the archive still lacks is written first. A record it does not take does not stop the freeze: the manifest and the tool's answer name it, and a report on the snapshot gets a limitation that says so. The list is complete even while the archive is locked. If the archive cannot be read, so that not every record could be compared, all three say that instead of passing off a partial list as the whole.
- **Prepare, in a thread.** The records are read in one read transaction on a read-only connection of its own, so all files show the archive at the same moment and nothing else waits. Every file but the manifest is written. The ids of the samples are then noted in the archive in small batches.
- **Register, on the event loop.** The task, the round and the holdout registry are checked again. Then one transaction gives the snapshot its version, writes the manifest and stores the `Snapshot` row. A measurement that was corrected while the files were being written marks the snapshot invalid at once.

Until it is registered there is no snapshot. A freeze that is refused, fails or is cancelled removes its folder. A crash can leave a folder and some sample ids behind; nothing lists or uses them.

Freezing again never changes an existing snapshot. It writes a new folder with the next version number.

Coverage example, checked with `coverage_of`: a one-hour window, a sample every 60 seconds, an allowed gap of 120 seconds, and no samples between minute 25 and minute 35. The silence is credited 60 seconds, the gap is 540 seconds, coverage is 3060 / 3600 = 0.85, and the snapshot is marked incomplete.

`verify()` returns true only when three things hold: the manifest file still has the digest stored in the archive, the file list in the manifest equals the stored list, and every file still has its listed digest. `run_local_analysis`, `publish_research_report` and `export-dataset` verify first. `ConfirmatoryRunner` is stricter: it also requires `complete` and refuses a folder with a missing or an extra file.

When a holdout is registered, its outcome measurements are left out of `measurements.jsonl`, and the manifest counts them in `measurements_excluded`. See [Research methodology](Research-Methodology.md).

## Export formats

| What | Format | Produced by |
| --- | --- | --- |
| Data snapshot | A folder of JSON Lines files and `manifest.json` | `freeze()` |
| Research report | `research_report_<artifact_id>.json` | `publish_research_report` |
| Training dataset | CSV files and `croissant.json` | `growbridge export-dataset` ([`dataset/command.py`](../../../src/growbridge/dataset/command.py)) |
| Result package | zip: README, report, protocol, analysis runs, dataset tables and spreadsheet copies | the workbench export buttons, `GET /wb/rounds/{round_id}/export` and `GET /wb/projects/{project_id}/export` ([`export/`](../../../src/growbridge/export)) |
| Legacy readings | CSV, at most 168 hours | `GET /history/export.csv` in [`api.py`](../../../src/growbridge/api.py) |

`growbridge export-dataset` exports one frozen snapshot for model training, as long-format CSV tables and a `croissant.json` that describes them. Its records come from the snapshot's own files; the live archive is consulted only to count measurements corrected after the freeze. It verifies the snapshot first: a snapshot whose files no longer match their digests is refused. Operator names do not appear in the output, only pseudonyms. It re-applies the holdout registry as it is at export time, so a holdout registered after the freeze still keeps its outcomes out. The command writes nothing to the data directory except the pseudonym key, and it refuses a data directory whose schema is older than the installed growbridge instead of upgrading it: start the daemon once with the new version, then export. The tables and columns, the pseudonyms and the free-text warning are on [Training dataset export](Training-Dataset-Export.md); the options and refusals are in the [CLI reference](CLI-Reference.md#export-dataset); the code is in [`dataset/command.py`](../../../src/growbridge/dataset/command.py).

The result package is for people: one zip per round or per project, built by the daemon when an operator clicks an export button. It verifies the round's snapshot first, holds the same dataset tables as `export-dataset` for every stage the round froze, and re-applies the holdout registry the same way; a round whose data would contain held-out outcomes is refused. What is inside, and when a button is greyed out, is on [Run a research round](Run-a-Research-Round.md#export-the-results).

## Tracing one reported number

Two functions in [`archive/ids.py`](../../../src/growbridge/archive/ids.py) do all the fingerprinting. `file_digest` is the SHA-256 of a file's bytes; it protects snapshot files, manifests, reports, analysis scripts and backups. `content_digest` is the SHA-256 of an object written as JSON with sorted keys; it identifies the content of a protocol or a run sheet, so an approval is tied to the exact run sheet that was reviewed.

```mermaid
flowchart LR
    A["Artifact row<br/>sha256 of the report file"] --> R["Report file<br/>snapshot_id, estimate, evidence_chain"]
    R --> S["Snapshot folder<br/>manifest.json"]
    S -->|"files: name and SHA-256"| M["measurements.jsonl"]
    S -->|"files: name and SHA-256"| P["samples.jsonl"]
    M --> MM["ManualMeasurement<br/>id, operator, plant, method"]
    P --> SR["SampleRecord<br/>id = device_id:rowid"]
    SR --> L["Legacy row in growbridge.sqlite3"]
    L --> D["AC5 reading"]
```

Suppose a report says the effect is 0.85. The steps back are:

1. **Report.** The `Artifact` row holds `sha256`, the `file_digest` of the report file. If the file was edited, the digests differ. The file names its `snapshot_id` and lists every snapshot it used in `evidence_chain` as `snapshot:<id>`.
2. **Snapshot.** Open `archive/snapshots/<id>/manifest.json` and run `verify()`. If it passes, the files are the ones the report was computed from.
3. **Measurements.** The effect was computed from `measurements.jsonl` of those snapshots, not from the live database ([`agents/handlers_report.py`](../../../src/growbridge/agents/handlers_report.py)). Each line has the measurement id, operator, plant, position, method and time.
4. **Samples.** Each line of `samples.jsonl` has the id `<device_id>:<rowid>`, the receive time, the clock flag and `data`, the decoded reading.
5. **Device reading.** The `rowid` is the row in the legacy `samples` table. After pruning (`retention_days`, 30 by default) the archive copy is the only one.
6. **Actions.** Each line of `actions.jsonl` has the `request_id`, the `created_at`, the write right number, the trigger, the operator, and the planned and confirmed level, so what the tent was actually set to can be compared with the run sheet.

## Backup

The code is `Backups` in [`runtime_backup.py`](../../../src/growbridge/runtime_backup.py) and `backup()` in [`archive/backup.py`](../../../src/growbridge/archive/backup.py). The steps for an operator are in [Notifications, daily reports and backup](Notifications-Reports-and-Backup.md).

- Backups run only when `backup_dir` is set. Without it, the runtime raises the warning alert `backup_unconfigured` at startup.
- Every `backup_interval_seconds` (6 hours by default) each of the six DiAGRI databases is copied to `<backup_dir>/<name>.sqlite3`. The copy uses SQLite's online backup on a separate read-only connection, so it is one consistent state and writers are not blocked.
- A copy replaces the previous backup only after `PRAGMA integrity_check` passes. A manifest with `sha256`, `size` and `created_at` is written next to it as `<name>.sqlite3.manifest.json`.
- A failed backup leaves the previous one untouched, raises the alert `backup` and is tried again after 300 seconds. The run-health probe `offsite_backup` fails when the oldest successful backup is older than two intervals.

What the backup does **not** cover:

- Snapshot folders, report files and confirmatory run folders. A restored database still knows their digests and can tell whether a file is intact. It cannot bring the file back.
- `sources/`, the literature agent's archive of the pages, PDFs and paper records it read (`<data_dir>/sources/<sha256>`). The database keeps each file's sha256, so damage to a file can be found; a file that is lost cannot be restored from the database. The deploy script sends code only and does not touch the data directory.
- The legacy `growbridge.sqlite3`, and the readings that still wait in memory to be stored in it. Samples that were already ingested are in `archive.sqlite3`; rows not yet ingested and waiting readings are lost with the file. If the file is sound when the other databases are restored, leave it in place: it has the readings received since the backup, and they are added to the restored archive after the start.
- Images. The code stores none.
- The configuration file and `host_id`.
- A single point in time across files. The six databases are copied one after another.

After a restore, stop the daemon and run `growbridge recovery bump --reason ...`. The recovery number goes up and every earlier write right, approval and session is void. See [Control and safety model](Control-and-Safety-Model.md).

## Model traces and pre-run copies are not evidence

With `model_trace` on, each model role run writes a trace under `<data_dir>/model_traces`, and the dev workbench with `--trace` also writes a pre-run copy of the data directory next to it. Both are debugging aids. They are not part of the archive, not in a snapshot, a report or the training-dataset export, and not in a backup. Neither a replay nor a pre-run copy copies `sources/`: a replay reads the original data directory's `sources/` read-only, so one made from a moved or backed-up copy, or on another machine, needs `sources/` carried along (see the runbook link below). Nothing in a report or a claim may cite them as a source, and replaying a trace proves nothing about the experiment: it only shows whether the current code behaves as it did. The research record is what the sections above describe. Traces hold prompts and web content in clear text and are never deleted automatically; see [A model run went wrong: use its trace](Troubleshooting-Runbook.md#a-model-run-went-wrong-use-its-trace).

## Where the code differs from the architecture document

- Section 11.4 backs up databases, raw images and an archive manifest. The code backs up the six SQLite databases only.
- Section 11.1 describes image records. The code has none.
- Section 6.2 gives an evidence card a crop, growth period, conditions and page reference. `EvidenceCard` has a source class, citation, claim, value, unit and two flags, and optionally a catalog variable, up to eight applicability ranges, a crop taxon, a cultivar, a growth stage and a free-text note on the conditions. It has no page reference.
- Section 11.2 records unit, position and calibration version for each sensor and separates status queries from planned sampling. `SampleRecord` has fields for source and quality, but ingestion from the legacy table cannot fill them.
- Section 11.1 says an artifact records its code hash and environment. `publish_research_report` leaves `code_sha256` and `environment` empty.

## See also

- [Research methodology](Research-Methodology.md)
- [Design decisions](Design-Decisions.md)
- [Notifications, daily reports and backup](Notifications-Reports-and-Backup.md)
- [Configuration reference](Configuration-Reference.md)
- [Status and known limitations](Status-and-Known-Limitations.md)
- [Glossary](Glossary.md)
