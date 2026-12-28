# Code structure and extension points

[简体中文](../zh-CN/Code-Structure-and-Extension-Points.md)

This page is for contributors who are about to change the code. It maps `src/growbridge/`, explains the rule that keeps the services apart, and gives the file, the protocol and the tests for each common extension.

## Two layers

The package has two layers. The **bridge**, GrowBridge, is the original daemon: top-level modules that own the BLE link, the sample history, the loopback HTTP API, the dashboard and the MCP tools. The **rest of DiAGRI** is a set of sub-packages, one per service, that [`runtime.py`](../../../src/growbridge/runtime.py) assembles when `auto_research` is on. With it off, `growbridge serve` runs the bridge alone. [Architecture overview](Architecture.md) explains what each service is responsible for at run time; this page says where the code is.

## The bridge: top-level modules

| Module | Owns |
| --- | --- |
| [`cli.py`](../../../src/growbridge/cli.py) | The `growbridge` command and its subcommands. `serve` starts either the bridge alone or the DiAGRI runtime. |
| [`config.py`](../../../src/growbridge/config.py) | `Settings` and `RoleModel`: the private configuration file, read by `load` and created by `initialize`. |
| [`protocol.py`](../../../src/growbridge/protocol.py) | The GGS v1 framing: `encode`, `Decoder`, `crc16`. |
| [`transport.py`](../../../src/growbridge/transport.py) | The BLE link: `NativeTransport` on macOS, `BleakTransport` on Linux, chosen by `make_transport`. |
| [`remote_ble.py`](../../../src/growbridge/remote_ble.py) | The BLE link through an edge computer over SSH: `SSHTransport` on the server side, and the helper the edge runs (`python -m growbridge.remote_ble`) with its pump-off guard. |
| [`native/BLEHelper.swift`](../../../src/growbridge/native/BLEHelper.swift) | The helper process that `NativeTransport` starts to reach the radio on macOS. |
| [`service.py`](../../../src/growbridge/service.py) | `Bridge`: the one owner of the BLE connection. Telemetry, requests and replies, the original controls and pump timing. |
| [`store.py`](../../../src/growbridge/store.py) | `Store`: the original SQLite history of samples and operations. Every write is one transaction, rolled back on any error. |
| [`reading_queue.py`](../../../src/growbridge/reading_queue.py) | `ReadingQueue`: the readings that wait in memory, in the order received, until `Store` has committed them. |
| [`api.py`](../../../src/growbridge/api.py) | `create_app`: the loopback HTTP API and the dashboard. It mounts the workbench router in DiAGRI mode. |
| [`httperror.py`](../../../src/growbridge/httperror.py) | `CodedHTTPError`: a refusal of the root app that carries its code, reason and params next to the plain `detail`. |
| [`body_limit.py`](../../../src/growbridge/body_limit.py) | `BodyLimit`: refuses a request body above `max_request_body_bytes` with 413 before any route runs. |
| [`dashboard.py`](../../../src/growbridge/dashboard.py), [`web/`](../../../src/growbridge/web) | Browser sessions for the dashboard, and its page, script and stylesheet. `web/tokens.css` holds the design tokens that both pages share. |
| [`web/workbench.html`](../../../src/growbridge/web/workbench.html), [`web/workbench/`](../../../src/growbridge/web/workbench) | The operator console served at `/workbench` in DiAGRI mode: plain ES modules, no build step and no npm package. `main.js` starts it, `router.js` maps the URL hash to a page, `api.js` calls `/wb`, `pages/` has one module per page, `ui/` the shared widgets, `i18n/` the Chinese and English texts and `denials.js` the message for each denial code. The scripts load only from the same origin and write text only with `textContent`. |
| [`mcp_server.py`](../../../src/growbridge/mcp_server.py), [`client.py`](../../../src/growbridge/client.py) | The MCP server over stdio, and the HTTP client it uses to reach the running daemon. |
| [`logging_setup.py`](../../../src/growbridge/logging_setup.py) | `configure_logging`: the one logging setup of `growbridge serve`, which keeps the HTTP libraries from logging request URLs. |

## The rest of DiAGRI: one package per service

| Package | Owns |
| --- | --- |
| [`archive/`](../../../src/growbridge/archive) | The project archive (`Archive` in `store.py`): append-only records, data snapshots, export, backup, storage pressure. `readings.py` reads a stage's samples in time buckets for the console's chart, and only their times for the data gaps. It also holds what every service shares: `models.py`, `db.py` (`Database`), `clock.py` (`Clock`) and `ids.py`. |
| [`workflow/`](../../../src/growbridge/workflow) | `WorkflowService`: round and stage state, approvals and history. `TaskBoard` in `tasks.py`: research tasks. `states.py`: the state enums. `listing.py`: read-only queries for the console, such as project summaries and the rounds waiting for a choice. `design_checks.py`: the append-only record of which rulebook version checked each saved protocol, submitted run sheet and approval. `late_interventions.py`: what waits in memory while another program holds the workflow database, and `require_writable`, the look at that lock before a write right is handed back. `stage_orders.py`: the note of a pause, stop, takeover or abort before it waits, so that a killed process does not forget it. |
| [`control/`](../../../src/growbridge/control) | `ControlService`: the single checkpoint for BLE writes. Write rights in `rights.py`, the action ledger and host registration in `ledger.py`, channel mapping and read-back in `device.py`. `late_ledger.py` keeps the records of a pump-off and of protection in a spare ledger while the ledger is locked, the disk is full or the file is damaged; `late_facts.py` says what may be recorded late, and `late_space.py` keeps 16 MB of room for it. `pump_off.py`: the pump-offs of the interlock, the watchdog and an operator, which wait for no record. |
| [`executor/`](../../../src/growbridge/executor) | `ExecutorEngine`: the deterministic tick that carries out the approved run sheet. Rule evaluation in `rules.py`, clock trust and link outages in `outage.py`. |
| [`observer/`](../../../src/growbridge/observer) | `Observer`: alert rules and the alert book, the notification outbox and channels, daily metrics and reports, run health and heartbeat. |
| [`planning/`](../../../src/growbridge/planning) | The checks, mostly pure functions: experimental-design checks in `design.py`, run-sheet validation in `validate.py`. The design rulebook (`rulebook.toml`, pinned by `rulebook.lock.json`) is loaded by `rulebook.py`, and `rule_links.py` tags findings with the rules behind them. Not everything is pure: `evidence_validity.py` also has wrappers that read the cited evidence cards from the archive. |
| [`research/`](../../../src/growbridge/research) | The analysis library: statistics, the confirmatory gate, `HoldoutRegistry`, report publishing and the code sandbox. |
| [`agents/`](../../../src/growbridge/agents) | The five model roles: prompts in `roles.py`, the tool registry in `tools.py`, tool handlers in `handlers*.py`, the agent loop, `Dispatcher`, `CallBudget` and the model client in `llm.py`. |
| [`compute/`](../../../src/growbridge/compute) | `ComputeService`: quota checks and job tracking. The `ComputeBackend` protocol. `FirecrestBackend`, unverified against CSC. |
| [`workbench/`](../../../src/growbridge/workbench) | The operator's HTTP routes under `/wb`: sessions, stage control, manual writes and reads in `api.py`; starting and steering a round in `rounds.py`; the read routes of the console (inbox, projects, readings, measurements, history, safety) in `reads.py`. Operator credentials, sessions and the entry decision in `auth.py`. The rulebook, read-only, for the console's rule explanations in `rulebook.py`. |
| [`vocab/`](../../../src/growbridge/vocab) | The variable catalog: one controlled vocabulary for every variable name. Loading and checking `catalog.toml` in `catalog.py`, the checks of a protocol and a measurement in `checks.py`, catalog proposals and the desk that confirms them in `proposals.py` and `desk.py`. |
| [`literature/`](../../../src/growbridge/literature) | What the literature role reaches outside with, and what it keeps: paper search in `openalex.py`, web search in `web_search.py`, fetching public pages in `fetch.py`, text extraction in a child process (`text.py`, `isolated.py`), the content-addressed source store in `store.py` and quote matching in `quotes.py`. `backends.py` builds them from the settings. |
| [`guide/`](../../../src/growbridge/guide) | The guided protocol setup: its fixed steps and their checks, the options it offers, the append-only record of a setup in `store.py`, the one-page draft a model may propose (`advisor.py`, `draft_prompt.py`, `draft_tool.py`), the crop table and the NCBI Taxonomy lookup, and `compose.py`, which builds the protocol and reviews it with the save route's checks. |
| [`export/`](../../../src/growbridge/export) | The one-click export: a round's or a project's frozen results as one zip, with README files in English or Chinese and tables a spreadsheet opens safely. |
| [`dataset/`](../../../src/growbridge/dataset) | The training-dataset export of one frozen snapshot: flat CSV tables and Croissant metadata, with operators pseudonymized and operators' free-text notes stripped from action triggers. `command.py` is the `export-dataset` command. |
| [`calibration/`](../../../src/growbridge/calibration) | What a tent's light, exhaust and pump were measured to do: the append-only runs, steps, pump amounts, results and marks in `store.py`; the archived samples a step uses, read with a query of its own that changes nothing, in `samples.py`; whether a step settled and the points of a part in `settle.py`; conversions between measured neighbours in `convert.py`; and in `book.py` which results are outdated and the ranges other code may read. Nothing is wired to it yet. |
| [`sim/`](../../../src/growbridge/sim) | Simulators and fixtures, used by the tests and by `growbridge simulate`. |

These top-level modules hold the services together, or sit next to them:

| Module | Owns |
| --- | --- |
| [`ports.py`](../../../src/growbridge/ports.py) | The contracts: the protocols `ControlPort`, `StagePort`, `WriteTransport`, `SampleSource` and `RecordSink`, and the values that cross them, such as `Actor`, `Denied`, `ActionRequest` and `StageEvent`. |
| [`codes.py`](../../../src/growbridge/codes.py), [`denial_codes.py`](../../../src/growbridge/denial_codes.py) | The registries of the message codes the server sends to the console, and of the denial reasons with the params each carries. |
| [`outlets.py`](../../../src/growbridge/outlets.py) | An outlet's on/off read from a raw sample, and whether a switched light has power. |
| [`jsonsafe.py`](../../../src/growbridge/jsonsafe.py) | `json_safe`: the one way to make an answer's values safe to write as JSON. |
| [`runtime.py`](../../../src/growbridge/runtime.py) | `build_runtime` creates one SQLite file per owner and wires the services. `Runtime.tick` is the once-a-second loop. `simulate_stage` is the simulated run. |
| [`start_pump_off.py`](../../../src/growbridge/start_pump_off.py) | The one pump-off `serve` sends when it cannot start because a database cannot be used: it reads the control ledger without changing it and builds no control service. |
| [`start_notice.py`](../../../src/growbridge/start_notice.py) | The one notice per channel when `serve` cannot start because a database or its disk cannot be used. It runs after the pump-off and notes each attempt in a small file, because the outbox's database may be the broken one. |
| [`runtime_agents.py`](../../../src/growbridge/runtime_agents.py) | Builds the role tools and the `Dispatcher` on the runtime's services. Nothing here is reachable from `Runtime.tick`. |
| [`runtime_access.py`](../../../src/growbridge/runtime_access.py) | The multi-user rules: greenhouse locks and access checks, built only when `multi_user` is on. |
| [`runtime_alerts.py`](../../../src/growbridge/runtime_alerts.py), [`runtime_waiting.py`](../../../src/growbridge/runtime_waiting.py) | The alerts the runtime raises about stages and research tasks: a stage waiting for a person, a task past its deadline. |
| [`runtime_auto.py`](../../../src/growbridge/runtime_auto.py) | `auto_step`, called every tick: `AutoResume` ends a pause by itself after a stable window, and it drives the automatic irrigation and the edge's pump-off records. |
| [`runtime_background.py`](../../../src/growbridge/runtime_background.py) | `Background`: tick steps that wait on a remote service or a long read run as background jobs, at most one of each name at a time. `hold` keeps a job that failed from starting again for a while. |
| [`runtime_backup.py`](../../../src/growbridge/runtime_backup.py) | `Backups`: scheduled online backups of the databases. |
| [`runtime_compute.py`](../../../src/growbridge/runtime_compute.py) | Whether `serve` starts the compute service, from the settings and the environment, and its input guard. |
| [`runtime_health.py`](../../../src/growbridge/runtime_health.py) | What the run health watches: the limit and the age of each thing. |
| [`runtime_heartbeat.py`](../../../src/growbridge/runtime_heartbeat.py) | The two external heartbeats, both or none, built from the environment. |
| [`runtime_ingest.py`](../../../src/growbridge/runtime_ingest.py) | `SampleIngest`: the archive step of the tick. It copies new samples into the archive, each with the device and the stage stored with it when it was received, and tries again on the next tick while the database is locked. |
| [`runtime_locks.py`](../../../src/growbridge/runtime_locks.py) | `LockedAlerts`: stores the alerts, notifications and results that waited in memory while the alert database could not be written, and tells the run health for how long (`observer/late_alerts.py` decides when a write is tried). `LockedLedger`: writes what a locked control ledger left waiting into it at every tick, tells the run health for how long it could not be written, and raises `database_locked` after 60 seconds. It also raises `ledger_unwritable` at once when the ledger cannot be written for another reason, and `spare_ledger` when the spare one could not be read. `LockedRecords`: raises `database_locked` when the workflow records (critical), the AI roles' records or the compute records (both warning) stay locked for 60 seconds, and closes it. |
| [`runtime_mirror.py`](../../../src/growbridge/runtime_mirror.py) | `InterventionMirror`: the copy of each workflow intervention into the archive. `ActionCopies`: the tick step `actions`, which writes the action records the archive lacks and raises the alert `action_archive`. |
| [`runtime_refusals.py`](../../../src/growbridge/runtime_refusals.py) | The executor step of the tick, and one alert for a write that keeps being refused. |
| [`runtime_report.py`](../../../src/growbridge/runtime_report.py) | `daily_report`: makes the daily reports that are due as a background job of the tick, with the samples read in a thread, and saves each one together with its notifications. |
| [`irrigation_run.py`](../../../src/growbridge/irrigation_run.py) | `run_planned_irrigation`: one planned irrigation runs the pump at most once and is recorded. A person's "start watering" and the automatic run both go through it. |
| [`auto_irrigation.py`](../../../src/growbridge/auto_irrigation.py) | `AutoIrrigation`: a planned irrigation marked automatic runs at its time when both switches are on. |
| [`edge_pump_off.py`](../../../src/growbridge/edge_pump_off.py) | `EdgePumpOffs`: what a pump-off the edge sent by itself changes in the stage records. |
| [`readiness.py`](../../../src/growbridge/readiness.py) | The device conditions an automatic action needs that cost no device read, named once for the automatic resume and the automatic irrigation. |
| [`replay_runtime.py`](../../../src/growbridge/replay_runtime.py), [`trace_cli.py`](../../../src/growbridge/trace_cli.py) | Replaying a recorded model run on a copy of the data, and the `growbridge trace` commands that show and replay a trace. |

## The dependency rule

The rule: a service imports the protocols in `ports.py` and the models in `archive/models.py`, and not another service's class. `runtime.py`, with the `runtime_*.py` modules split out of it (such as `runtime_agents.py`, `runtime_backup.py` and `runtime_access.py`), is where the services are built and each is handed its collaborators. This is what lets a test give the workflow service a `FakeControl`, or the executor a `FakeClock`, without starting anything else. The reasons behind the split are on [Design decisions](Design-Decisions.md). The rule is kept for the packages; the top-level modules are not held to it. `irrigation_run.py`, `auto_irrigation.py`, `edge_pump_off.py` and `readiness.py` work on the wiring side next to `runtime_auto.py` and import the classes of the services they act on. The packages depart from the rule in many places, and every package's departures are listed below.

```mermaid
flowchart TD
    cli["cli.py<br/>growbridge command"]
    runtime["runtime.py and runtime_*.py<br/>wiring and tick loop"]
    subgraph services["DiAGRI services"]
        workflow["workflow/"]
        control["control/"]
        executor["executor/"]
        observer["observer/"]
        agents["agents/"]
        workbench["workbench/"]
        archive["archive/"]
        compute["compute/"]
    end
    libs["planning/ and research/<br/>checks and analysis"]
    contracts["ports.py and archive/models.py<br/>protocols and shared models"]
    bridge["service.py and store.py<br/>the bridge"]
    cli --> runtime
    runtime --> services
    runtime --> libs
    services --> contracts
    libs --> contracts
    workflow -.-> control
    workflow -.-> observer
    workflow -.-> libs
    workflow -.-> bridge
    observer -.-> control
    observer -.-> archive
    observer -.-> workflow
    observer -.-> libs
    executor -.-> observer
    control -.-> bridge
    control -.-> libs
    archive -.-> bridge
    archive -.-> agents
    libs -.-> archive
    libs -.-> agents
    agents -.-> workflow
    agents -.-> observer
    agents -.-> archive
    agents -.-> compute
    agents -.-> libs
    workbench -.-> workflow
    workbench -.-> observer
    workbench -.-> archive
    workbench -.-> compute
    workbench -.-> control
    workbench -.-> agents
    workbench -.-> libs
```

Solid arrows are imports the rule allows. Dotted arrows are the departures listed below; one arrow stands for all the departures from one package into another. An arrow into `archive/` stands for its modules other than the contracts and the shared infrastructure, such as `store.py` with `Archive`. The diagram leaves out `sim/` and `calibration/`; `vocab/`, `literature/`, `guide/`, `export/` and `dataset/`, whose departures are only in the table; and the top-level `irrigation_run.py` and `jsonsafe.py` that `workbench/` imports. `research/stats.py` importing `planning/treatment.py` has no arrow of its own, because both packages are in the same box.

Besides the two contract modules, every package may import the shared infrastructure: `archive/clock.py`, `archive/db.py`, `archive/ids.py`, `workflow/states.py` (which imports nothing from the package), `config.py`, `outlets.py` (an outlet's on/off and a light's power read from a raw sample; it imports nothing from `growbridge`), and `codes.py` with `denial_codes.py` (the message codes: `ports.py` imports `codes.py`, which imports `denial_codes.py`). Importing the `growbridge` package itself, for its `__version__` or its folder, is allowed too.

Of the packages listed under "The rest of DiAGRI" above, only `compute/`, `vocab/` and `calibration/` follow the rule exactly: `vocab/` imports only `ports.py` and the archive's `models.py`, `ids.py`, `clock.py` and `db.py`, and `calibration/` only those four and `outlets.py`. The other packages depart from it in the places below. [`tests/docs/test_code_structure_imports.py`](../../../tests/docs/test_code_structure_imports.py) holds this table against the code: for each package, the packages and top-level modules its rows name in "What it imports" must be exactly the ones its imports reach outside the rule, in both languages. It also checks that the tables above name every package and every top-level module.

| Where | What it imports | Why it is there |
| --- | --- | --- |
| [`workflow/service.py`](../../../src/growbridge/workflow/service.py) | Checks from `planning/` (`evidence_validity.py`, `measurement_tasks.py`, `treatment.py`, `validate.py`, `writes.py`), and from `vocab/` the catalog with `check_protocol`, `taxon_problems`, `CatalogDesk` and `CatalogProposals` | The workflow service runs the planning checks on a run sheet when it is submitted, approved and started, checks a new protocol's variables and crop against the catalog, and builds the catalog, with its confirmed proposals, that those checks read. |
| [`workflow/design_checks.py`](../../../src/growbridge/workflow/design_checks.py) | `check_experimental_design` from `planning/design.py`, `with_rules` from `planning/rule_links.py`, `Rulebook` and `packaged_rulebook` from `planning/rulebook.py` | The record of a design check reruns the design checks and stores their findings tagged with the rules of the rulebook version it names. |
| [`workflow/device_test.py`](../../../src/growbridge/workflow/device_test.py) | `BridgeError` from `service.py`; `refusals` from `control/refusals.py` and `changed_nothing` from `control/device.py` | When the link fails while a device test snapshots its channel, the bridge's error becomes the control package's `no_live_link` refusal and nothing is written. `changed_nothing` tells whether the test write certainly left the device as it was. |
| [`workflow/hand_control.py`](../../../src/growbridge/workflow/hand_control.py) | `switchable` from `control/outlet_roles.py`, `not_switchable` from `control/rights.py` | A switch by hand asks the control package which outlets may be switched, and refuses the others with its refusal. |
| [`workflow/access.py`](../../../src/growbridge/workflow/access.py), [`workflow/naming.py`](../../../src/growbridge/workflow/naming.py) | `Alert` from `observer/alerts.py`; `TEXT_LANGUAGE` from `research/notes.py` | The access rules decide which alerts an operator sees. Names fall back to the language of the plain-text fields. |
| [`observer/service.py`](../../../src/growbridge/observer/service.py) | `ControlService` from `control/service.py`, `Archive` from `archive/store.py` | `build_observer` takes the real control service and archive. It hands the control service's readings to the observer, and its safety configuration, its light outlet and the archive to the observer's watches. |
| [`observer/frozen_watch.py`](../../../src/growbridge/observer/frozen_watch.py), [`observer/light_watch.py`](../../../src/growbridge/observer/light_watch.py), [`observer/stage_checks.py`](../../../src/growbridge/observer/stage_checks.py) | `Archive` from `archive/store.py`; `stage_checks.py` also `outside_window` from `archive/snapshot.py`, and `manual_tasks` and `window.py` from `planning/` | The watches work on the archive directly: frozen periods and sensor history, light history, task records and measurements. The stage checks reuse the planning package's task schedule and data window. |
| [`observer/episodes.py`](../../../src/growbridge/observer/episodes.py) | `FINISHED_STATES` from `workflow/store.py`; `readings.py` and `until_stopped` from `archive/` | An episode of a finished stage ends when the stage did. The data gaps are found from the times of the samples, read in a thread that stops when its caller is gone. |
| [`observer/report.py`](../../../src/growbridge/observer/report.py) | `changed_nothing` from `control/device.py` | The daily report marks a protection write that changed nothing on the device by the control package's own rule. |
| [`executor/watchdog.py`](../../../src/growbridge/executor/watchdog.py) | `AlertHook` and `Severity` from `observer/alerts.py` | The unexpected-pump watchdog raises its alerts through a hook the runtime sets, typed with the observer's types. |
| [`planning/evidence_validity.py`](../../../src/growbridge/planning/evidence_validity.py) | `Archive` from `archive/store.py`, and `archive/evidence_book.py`, `evidence_ledger.py` and `evidence_status.py` | Next to its pure checks, the module has wrappers that read the cited cards, their statuses and their origins from the archive. |
| `planning/` (`evidence_validity.py`, `measurement_tasks.py`, `requirements.py`, `treatment.py`, `validate.py`) | `Catalog`, with `packaged_catalog` and `Variable`, from `vocab/` | The checks look variables up in the variable catalog. |
| [`research/round_cards.py`](../../../src/growbridge/research/round_cards.py) | `load_report` and `report_snapshots` from `agents/memory_rounds.py`, `MemorySources` from `agents/memory_sources.py`, `EvidenceOrigin` from `archive/evidence_ledger.py`, and `Catalog` and `checked_card` from `vocab/` | Turning a delivered round's report into an evidence card reads the report and the snapshots it rests on through the agents' round-memory functions, and checks the card against the catalog. |
| [`research/stats.py`](../../../src/growbridge/research/stats.py), [`research/holdout.py`](../../../src/growbridge/research/holdout.py) | `unit_of` from `planning/treatment.py` (in `stats.py`); `Catalog` and `packaged_catalog` from `vocab/` | The statistics find the allocation a measured position belongs to with the planning function. Both modules look variables up in the catalog. |
| [`control/service.py`](../../../src/growbridge/control/service.py), [`control/device.py`](../../../src/growbridge/control/device.py), [`control/pump_guard.py`](../../../src/growbridge/control/pump_guard.py) | `Bridge`, `BridgeError` from `service.py` (`pump_guard.py` imports `Bridge` only) | The control service wraps the bridge; the pump guard arms the edge's pump-off through it. |
| [`control/refusals.py`](../../../src/growbridge/control/refusals.py) | `protection_sensor_findings` from [`planning/validate.py`](../../../src/growbridge/planning/validate.py) | Approving a safety configuration reuses the run-sheet check of each protection rule's sensor and unit instead of keeping a second copy. |
| [`archive/source.py`](../../../src/growbridge/archive/source.py) | `Store` from `store.py` | The adapter that reads the bridge's sample history into the archive. |
| [`archive/datacopy.py`](../../../src/growbridge/archive/datacopy.py) | `TRACE_DIR` from `agents/trace.py`, `SOURCES_DIR` from `literature/store.py` | A copy of the data directory leaves out the model traces and the shared source store, and takes their directory names from the packages that own them. |
| [`archive/snapshot.py`](../../../src/growbridge/archive/snapshot.py) | `Catalog` and `packaged_catalog` from `vocab/` | A frozen snapshot records the catalog entries of the variables it holds. |
| `agents/handlers_*.py` | Functions and result types from `planning/` and `research/`; `archive/snapshot.py` and `archive/evidence_relations.py`; `compute/refusals.py`; two alert kinds from `observer/stage_checks.py`, and `observer/episodes.py`; `literature/` and `vocab/` | The tool handlers call the checks, the analysis library, the literature search and the catalog directly. The auditor's findings use the stage checks' alert kinds. |
| [`agents/context.py`](../../../src/growbridge/agents/context.py), `agents/memory*.py`, [`agents/evidence_query.py`](../../../src/growbridge/agents/evidence_query.py), `agents/literature_*.py` | `TaskBoard`, `listing.py`, `naming.py` and `denials.py` from `workflow/`; `allocated` and `protocol_variables` from `planning/`; `episodes.py` from `observer/`; `Archive` and the evidence modules from `archive/`; `TEXT_LANGUAGE` from `research/notes.py`; `literature/quotes.py`, `literature/store.py` and `vocab/` | A role's context and memory are put together from the task board, the project listing, the observer's episodes and the closed rounds. The evidence query reads cards with their status from the archive. The literature role's cards are checked against the archived source text and the catalog, and the end of a literature task is summarised from the archive. |
| [`agents/dispatch.py`](../../../src/growbridge/agents/dispatch.py) | `TaskBoard` from `workflow/tasks.py`, `Archive` from `archive/store.py`, `copy_data_dir` from `archive/datacopy.py`, `TEXT_LANGUAGE` from `research/notes.py` | The dispatcher's task board and archive parameters are typed with their classes. When the trace settings ask for it, it copies the data directory next to a run's trace before the run. |
| [`workbench/api.py`](../../../src/growbridge/workbench/api.py), [`workbench/rounds.py`](../../../src/growbridge/workbench/rounds.py), [`workbench/reads.py`](../../../src/growbridge/workbench/reads.py) and most other `workbench/` modules | From `workflow/`: `workflow/service.py` (`WorkflowService`), `tasks.py` (`TaskBoard`), `workflow/store.py`, `access.py`, `locks.py`, `device_test.py`, `hand_control.py`, `permissions.py` (`require_operator`), `listing.py`, `naming.py`, `design_checks.py` and the denial modules. From `archive/`: `archive/store.py` (`Archive`), `readings.py` and the evidence modules. `alerts.py` (`AlertBook`) and `device_notes.py` from `observer/`; `compute/service.py` (`ComputeService`); `conversation.py` and `budget.py` from `agents/`; `outlet_roles.py` from `control/` | The workbench is handed the real services and names their classes in its type annotations. `rounds.py` types the call budget with a protocol of its own, but imports the `BudgetUsage` that the protocol returns. |
| The same `workbench/` modules | From `planning/`: `design.py`, `evidence_validity.py`, `manual_tasks.py`, `measurement_tasks.py`, `rule_links.py`. From `research/`: `analysis.py`, `holdout.py`, `notes.py`, `preregistration.py`, `round_cards.py`. `guide/`, `export/`, `literature/store.py` and `vocab/`. The top-level `irrigation_run.py` and `jsonsafe.py` | The routes call the checks and these libraries directly: the guided setup's routes use `guide/`, the export routes and the console's export state use `export/`, and the evidence and catalog routes use `literature/` and `vocab/`. A person's "start watering" goes through `irrigation_run.py`, the same path as the automatic run, and `jsonsafe.py` makes answers safe to write as JSON. The rule explanations and the design check results carry the rules through `rule_links.py`. |
| [`literature/backends.py`](../../../src/growbridge/literature/backends.py), [`literature/web_search.py`](../../../src/growbridge/literature/web_search.py) | `role_price` from `agents/dispatch.py`, `TokenPrice` from `agents/llm.py` | The web search is a model call, priced like the literature role's own calls. |
| [`guide/advisor.py`](../../../src/growbridge/guide/advisor.py), [`guide/services.py`](../../../src/growbridge/guide/services.py) | `CallBudget` and `PatientBudget` from `agents/budget.py`, `role_price` from `agents/dispatch.py`, `ModelClient` from `agents/llm.py` | The guide's one model call reserves and charges the same call budget and uses the same model client as the roles, outside the dispatcher. |
| [`guide/compose.py`](../../../src/growbridge/guide/compose.py), [`guide/steps.py`](../../../src/growbridge/guide/steps.py) and the other `guide/` modules | `checked_protocol` from `workbench/rounds.py` (in `compose.py`); `check_experimental_design`, `randomize_series`, `randomize_tents` and `estimate_sample_size` from `planning/design.py`; `Catalog`, `check_protocol`, `taxon_problems` and `proposal_problems` from `vocab/` | The finished setup is reviewed with exactly the checks the protocol save route applies, so the review never disagrees with the save. The steps offer and check variables against the catalog, and the draft randomizes with the design functions. |
| [`export/bundle.py`](../../../src/growbridge/export/bundle.py), [`export/readiness.py`](../../../src/growbridge/export/readiness.py), [`export/service.py`](../../../src/growbridge/export/service.py) | `Archive` from `archive/store.py` and `archive/snapshot.py`; `WorkflowService`, `WorkflowStore`, `project_detail` and `denials` from `workflow/`; `ConfirmatoryRunner` and `HoldoutRegistry` from `research/`; `_report_artifact` and `_report_path` from `workbench/rounds.py`; the tables, Croissant metadata and pseudonyms from `dataset/` | A round's zip holds its frozen snapshot, its analysis runs, its published report and its training dataset, so the export reads each where its owner keeps it; it finds the report with the round routes' own helpers, and refuses with the workflow's denials. |
| [`export/readme.py`](../../../src/growbridge/export/readme.py), [`export/spreadsheet.py`](../../../src/growbridge/export/spreadsheet.py) | `TABLES`, `Table` and `table` from `dataset/schema.py` | The README describes every column, and the spreadsheet copy formats each one, from the dataset's own schema. |
| [`dataset/command.py`](../../../src/growbridge/dataset/command.py), [`dataset/source.py`](../../../src/growbridge/dataset/source.py) and the other `dataset/` modules | `Archive` from `archive/store.py` and `archive/snapshot.py`; `WorkflowStore` from `workflow/store.py` and `stage_place` from `workflow/naming.py`; `HoldoutRegistry` and `Holdout` from `research/holdout.py`; `unit_of` from `planning/treatment.py`; `Catalog`, `merged_catalog`, `read_confirmed_entries` and `context_prefixes` from `vocab/` | The command resolves a snapshot, its stages and its held-out outcomes from the data directory. The rows take each measurement's allocation from the planning function and each variable's entry from the catalog with its confirmed proposals. The place and name of each stage come from the workflow's own naming function, so the dataset and the console name a stage alike. |
| `sim/` ([`control.py`](../../../src/growbridge/sim/control.py), [`compute.py`](../../../src/growbridge/sim/compute.py), [`llm.py`](../../../src/growbridge/sim/llm.py), [`device.py`](../../../src/growbridge/sim/device.py)) | `snapshot_digest` from `control/snapshots.py`, the backend's job and error types from `compute/backend.py`, `ModelReply` and `ToolCall` from `agents/llm.py`; `encode` from `protocol.py` and `NoEdgeGuard` from `transport.py` | The simulators stand in for the control service, a compute backend, the model client and the BLE link. They take the real code's digest, types and GGS framing, so that what they return has the real form. |

Of the packages, only `control/` and `workflow/device_test.py` import from the bridge's `service.py`, only `archive/source.py` imports its `store.py`, and only `sim/device.py` imports `protocol.py` and `transport.py`.

The tool handlers also receive the real services through `Deps` in [`agents/handlers_common.py`](../../../src/growbridge/agents/handlers_common.py), whose fields are typed `Any`. A grep on imports therefore does not show everything they use. To check a package yourself:

```sh
grep -rnE '^[[:space:]]*(from|import) +growbridge\.' src/growbridge/executor
```

## Extension points

Each entry names the file to change, the contract to satisfy and the tests to add. Tests follow the no-network rule in [Development setup, testing and CI](Development-Setup-Testing-and-CI.md).

### A new notification channel

- **File.** [`observer/channels.py`](../../../src/growbridge/observer/channels.py).
- **Contract.** The `NotifyChannel` protocol: `async def send(self, text: str) -> Outcome`, where the outcome is `accepted`, `unknown` (the request may have arrived) or `failed` (it certainly did not). Secrets and endpoints come from environment variables only.
- **Wiring.** `default_channels` in `runtime.py` returns the channels by name. The outbox stores that name with each notification and retries anything not accepted.
- **Tests.** Follow [`tests/observer/test_observer_channels.py`](../../../tests/observer/test_observer_channels.py): an `httpx.MockTransport` for every response and network error, and the outcome each one maps to.

No channel has been tried against a real service. See [Status and known limitations](Status-and-Known-Limitations.md).

### A new compute backend

- **File.** [`compute/backend.py`](../../../src/growbridge/compute/backend.py) holds the contract. Put the adapter next to [`compute/firecrest.py`](../../../src/growbridge/compute/firecrest.py).
- **Contract.** The `ComputeBackend` protocol: `submit`, `find_by_name`, `status`, `fetch`, `cleanup_by_name`, `cancel` and `balance`. `submit` receives the job name `gb-<attempt_id>`, and `find_by_name` must find the job again by that name, so that a lost receipt is reconciled and not resubmitted. `fetch` and `cleanup_by_name` receive the job name too, not the job id: they must work for a job that is no longer listed, and a cleanup that finds nothing left is a success. `status` receives the job id and must raise `JobNotListed` when it could read the list and the job is not in it; with any other error the attempt is shown as a failed call (`backend_error`), not as a job that is not listed (`outcome_unknown`). Raise `SubmitRejected` when the job was certainly not accepted and `BackendError` when the outcome is uncertain.
- **Wiring.** `build_runtime` takes `compute_backend`, `compute_templates` and `compute_members`. `serve` passes them from `compute_options` in [`runtime_compute.py`](../../../src/growbridge/runtime_compute.py) only when the compute service is fully configured, and then installs the input guard that scope-checks every input the model names. A new backend is chosen there.
- **Tests.** [`tests/compute/`](../../../tests/compute) drives `ComputeService` with `FakeBackend`. Test the adapter's own refusals as [`tests/compute/test_compute_firecrest.py`](../../../tests/compute/test_compute_firecrest.py) does.

`FirecrestBackend` takes an injectable client, so every test runs without `pyfirecrest`. It reports no usage and no balance (the API has none): the service charges a job's whole reservation and an operator enters the balance.

### A new tool for a model role

- **Files.** Add the name to `ROLE_TOOLS` in [`agents/tools.py`](../../../src/growbridge/agents/tools.py) and build the `Tool` in the role's handler module, for example [`agents/handlers_researcher.py`](../../../src/growbridge/agents/handlers_researcher.py). `build_role_tools` raises an error when the two lists differ.
- **Contract.** The input model subclasses `ToolInput`, which forbids unknown fields, so a field such as `role` or `approved` fails validation. The handler acts as `actor_for(role)` and never takes an identity from its input. Set `writes`, `sandbox` and `reads_web` truthfully: the agent loop hides write and sandbox tools after a web-reading tool has run.
- **Rule 1: no control.** A tool must not approve, start, pause, resume or stop a stage, or write to the device. The names in `CONTROL_TOOLS` can never reach a model role, and a new tool must not offer the same thing under another name.
- **Rule 2: scope every id.** An id that the model supplies is a claim, not a fact. Take the caller's `task_id`, resolve it, and check that the snapshot, round or stage belongs to that task's project before anything is read or created. `own_task`, `scoped_snapshot` and `require_round` do this and refuse with `Denied("scope")`.
- **Tests.** The registry tests in [`tests/agents/test_agents_tools.py`](../../../tests/agents/test_agents_tools.py) and [`tests/dispatch/test_dispatch_toolsets.py`](../../../tests/dispatch/test_dispatch_toolsets.py), a behavior test in the role's `tests/dispatch/test_dispatch_*.py`, and scope tests modeled on [`tests/dispatch/test_dispatch_snapshot_scope.py`](../../../tests/dispatch/test_dispatch_snapshot_scope.py): an id from another project, an unknown id, a task of another role.

### A new feedback or protection rule shape

- **Files.** The models `FeedbackRule`, `ProtectionRule`, `Condition` and `RuleAction` in [`archive/models.py`](../../../src/growbridge/archive/models.py). Evaluation in [`executor/rules.py`](../../../src/growbridge/executor/rules.py). Checks before review in [`planning/validate.py`](../../../src/growbridge/planning/validate.py).
- **Contract.** `evaluate_feedback` and `evaluate_protection` are pure: they take the rule, a reading, the previous `RuleState` and `now_mono`, and return a `Decision`. Durations are measured on the monotonic timestamps only. A reading drives a rule only when `valid_reading` accepts it; otherwise the rule takes no action and its timer starts again, and a feedback rule whose `on_missing` is `pause` asks for a pause. `validate_run_sheet` returns `Finding` objects, and a blocking finding keeps the run sheet from review.
- **Also check.** The protection write right lists the exact levels of the approved rules, and `check_scope` in `control/rights.py` refuses any other value. The workflow service refuses to start a stage with `safety_conflict` when `safety_conflicts` finds a protection rule on a channel that the run sheet does not make host-controlled. A new kind of action has to pass both.
- **Tests.** [`tests/rules/`](../../../tests/rules) for evaluation, [`tests/planning/test_planning_validate.py`](../../../tests/planning/test_planning_validate.py) for validation, and [`tests/executor/`](../../../tests/executor) for the tick. Extend `humidity_rule` and `make_safety` in `sim/fixtures.py` if the new shape needs a sample.

### A sandbox for another platform

- **File.** [`research/sandbox.py`](../../../src/growbridge/research/sandbox.py), with the limits and the output capture in [`research/sandbox_limits.py`](../../../src/growbridge/research/sandbox_limits.py).
- **Contract.** The `Sandbox` protocol: `run(script, snapshot_dir, out_dir, timeout) -> SandboxResult`. The child process has no network, a read-only view of the snapshot, write access to `out_dir` only, an empty environment and no stdin. Before the script starts, `Limits` caps its CPU time, the size of any file it writes (64 MiB) and its open files (256) inside the child, soft and hard limit alike, except that the hard CPU limit is one second above the soft one. The CPU time defaults to the timeout once for every CPU, because a numeric library's threads spend it on every core. The child stays in the server's process group, so Ctrl-C and the service manager reach it. `SandboxResult.stopped_by` names the limit that stopped the run: `timeout`, `memory` or `cpu`, or none when the script ended by itself. The exit status is kept, and stderr ends with a `[sandbox] stopped: …` note. `ConfirmatoryRunner` copies it into `AnalysisRun.stopped_by`. Both backends run the script through `execute_captured`, which keeps at most 1 MiB of each output stream (its start and its end), and afterwards remove from `out_dir` every link or special file the script left, noting them in stderr. `out_dir` is final when `run` returns: on macOS the script cannot start other processes, and on Linux `run` waits until the sandbox's PID namespace has ended. When it cannot show that, it deletes `out_dir` without following any link (where the delete fails, what is left is locked, mode 000, as `<out_dir>.unsafe`) and raises `UnsafeOutput`, which the runner records as a failed run.
- **Wiring.** `make_sandbox` in the same file chooses the backend; `make_runtime_sandbox` in `runtime.py` calls it with the runtime's deny list. Where no backend is usable, or its startup check fails, it returns `RefusingSandbox`, which runs nothing: its `sandbox_unavailable` refusal makes `ConfirmatoryRunner` release the attempt rather than record a failed run. Keep that fallback.
- **Tests.** The macOS tests in [`tests/research/test_research_sandbox.py`](../../../tests/research/test_research_sandbox.py) and the Linux tests in [`tests/research/test_research_sandbox_linux.py`](../../../tests/research/test_research_sandbox_linux.py) and [`tests/research/test_research_sandbox_limits_linux.py`](../../../tests/research/test_research_sandbox_limits_linux.py) are the behavior a new backend must reproduce under its own skip condition: no network, no write outside `out_dir`, no credentials from the parent, a timeout that stops the script, and limits that stop it and name themselves in `stopped_by`. The last tests in [`tests/research/test_research_analysis.py`](../../../tests/research/test_research_analysis.py) show that a backend in which Python cannot start is refused at startup and leaves the confirmatory attempt unused.

Two backends exist: `SeatbeltSandbox` on macOS and `BubblewrapSandbox` on Linux. The macOS profile denies by default. The script may start only the interpreter's own binaries, so it gets no fork, no network, no system service and no shared memory. It reads only the system paths Python needs, the interpreter's installation, the snapshot, the script's folder and `out_dir`. A small bootstrap sets the limits and then replaces itself with the script. Before the backend is used, a probe script must start under that profile and bootstrap and write to its output, once per process for each interpreter and deny list; otherwise analysis scripts are refused and the log says why. macOS enforces no memory limit on it, so the parent stops the run once its physical footprint passes 4 GiB, or when the footprint of a script still running cannot be read. The Linux backend needs `/usr/bin/bwrap`, `/usr/bin/prlimit` and `/usr/bin/systemd-run`. `prlimit` sets the address space and the limits above before bwrap starts. Each script runs in a transient user scope whose cgroup caps its memory (4 GiB, no swap) and its processes and threads (256); a run the kernel kills at the memory cap reports `stopped_by` `memory`. The backend proves once per process with a probe script that it isolates and that the cgroup stops the probe at each cap, not merely somewhere; otherwise analysis scripts are refused and the log says why. The interpreter's installations are mounted read-only, and a link on the way to the interpreter that no mount holds is recreated inside the sandbox. An example is a uv venv's `.python/cpython-3.12-<platform>`, which points at the versioned folder. Without it the venv's `python` could not start there, and the probe refused the backend.

### A new stage event

- **Files.** `StageEventKind` in [`ports.py`](../../../src/growbridge/ports.py), and what the event does to a stage in `_plan_event` in [`workflow/service.py`](../../../src/growbridge/workflow/service.py).
- **Contract.** `report` raises while another program holds the workflow database. A reporter that sees its cause again, as the executor does on every tick, needs nothing more: it reports again. An event that its reporter says only once must be added to `said_once` in [`workflow/late_interventions.py`](../../../src/growbridge/workflow/late_interventions.py). It then waits in memory, and `report` returns as usual. Without that, a lock at the wrong moment loses the event for good.
- **Hand-overs.** Code that hands a write right back and then records it in the workflow database calls `require_writable` directly before the hand-over, and once more before a grant when it waited in between. An operator's order that takes writing away and waits before it is saved also belongs inside `StageOrders.given` ([`workflow/stage_orders.py`](../../../src/growbridge/workflow/stage_orders.py)), from after its checks to its save: otherwise a process killed during the wait forgets it, and the stage resumes by itself.
- **Tests.** [`tests/workflow/test_workflow_locked.py`](../../../tests/workflow/test_workflow_locked.py) covers both kinds of event and the hand-overs.

### A new console page

- **Files.** Add `pages/<name>.js` under [`web/workbench/`](../../../src/growbridge/web/workbench) and a route in `FLAT` or `WITH_ID` in `router.js`; `main.js` loads a page on its first visit. A page builds its elements with the helpers in `ui/dom.js` and sets text with `textContent`. Never use `innerHTML`: a test in `tests/web/` fails the build if a console script does.
- **Texts.** Add every text in both languages to the matching catalog in `i18n/`, for example `stages.zh.js` and `stages.en.js` for the stage page or `admin.zh.js` and `admin.en.js` for the administration page. `zh.js` and `en.js` merge the catalogs and hold the texts that have none of their own; import a new catalog in both. A test requires the same keys in both languages. A new denial code needs its two messages in `denials.js`.
- **Writes.** A page that writes goes through `api.js`, which sends the headers the server needs and asks for the password again once on `reauth_required`. After a control action, read the object again; do not update the screen by guessing the result.
- **Tests.** Put the logic that can be tested without a browser in a module of its own and test it in `tests/web/` with `node --test`.

### A new BLE transport

- **File.** [`transport.py`](../../../src/growbridge/transport.py).
- **Contract.** The `WriteTransport` protocol in `ports.py`: the attribute `connected` and the methods `connect(callback)`, `send(command)`, `close()` and `halt()`. `halt` returns `True` only when the old write path is confirmed unable to write again. A timeout or an error returns `False`. After `halt`, `send` must refuse.
- **Wiring.** `make_transport` picks the class by platform. `Bridge` and `build_runtime` accept any `transport_factory`, which is how the tests pass `SimulatedTransport`.
- **Tests.** [`tests/transport/test_transport_bleak_halt.py`](../../../tests/transport/test_transport_bleak_halt.py) is the pattern: one test for each way `halt` can fail to confirm, and one for `send` after `halt`.

The control service relies on `halt` when write rights change hands. [Control and safety model](Control-and-Safety-Model.md) explains why a timeout cannot count as confirmation.

## What the running daemon does not wire yet

These pieces exist as code and tests, and `growbridge serve` does not connect them. Each is a place where a contributor could add something.

1. **A page or a command for the research goal.** The entry point exists as workbench routes in [`workbench/rounds.py`](../../../src/growbridge/workbench/rounds.py). They call `create_project`, `save_protocol` and `create_round` on `WorkflowService`, `CallBudget.set`, and `TaskBoard.create` for the first orchestrator task. The operator console at `/workbench` sits on top of them and of the read routes; there is no CLI command, and a few reads still have no route; [Run a research round](Run-a-Research-Round.md) lists them. A new route goes into `rounds.py` or `api.py` behind the workbench's `operator` or `fresh` dependency. Its tests in [`tests/workbench/`](../../../tests/workbench/) show that a role token, a missing session, a foreign origin and a session of the other entry are refused.
2. **A compute backend.** See above: `serve` passes no `compute_backend`.
3. **The heartbeat endpoints.** `build_runtime` takes `heartbeats`, a pair of `Heartbeat` objects. `serve` builds them in [`runtime_heartbeat.py`](../../../src/growbridge/runtime_heartbeat.py) from `GROWBRIDGE_HEARTBEAT_HOST_URL` and `GROWBRIDGE_HEARTBEAT_RUN_URL`: both or neither. A different monitoring service would be a new `Heartbeat` pair built there.
4. **Another literature source.** The literature agent's backends are built in [`literature/backends.py`](../../../src/growbridge/literature/backends.py) (`build_backends`: OpenAlex for papers, Anthropic's web search tool, the fetcher) and handed to the tools through `Deps.literature` by `role_tools` in `runtime_agents.py`, together with the source store (`Deps.sources`, `<data_dir>/sources`) and `literature_limits`. A new source is a new backend there plus a tool in `agents/handlers_literature.py`; the tool must be listed in `ROLE_TOOLS` and in the tables the docs and the workbench keep. Only `propose_evidence_card` and `report_no_sources` may be marked `quarantined_write`.

[Status and known limitations](Status-and-Known-Limitations.md) keeps the full list.

## See also

- [Architecture overview](Architecture.md)
- [Design decisions](Design-Decisions.md)
- [Control and safety model](Control-and-Safety-Model.md)
- [The agents](The-Five-Agents.md)
- [Development setup, testing and CI](Development-Setup-Testing-and-CI.md)
- [Glossary](Glossary.md)
