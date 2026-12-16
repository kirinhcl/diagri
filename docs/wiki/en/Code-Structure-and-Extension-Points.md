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
| [`native/BLEHelper.swift`](../../../src/growbridge/native/BLEHelper.swift) | The helper process that `NativeTransport` starts to reach the radio on macOS. |
| [`service.py`](../../../src/growbridge/service.py) | `Bridge`: the one owner of the BLE connection. Telemetry, requests and replies, the original controls and pump timing. |
| [`store.py`](../../../src/growbridge/store.py) | `Store`: the original SQLite history of samples and operations. |
| [`api.py`](../../../src/growbridge/api.py) | `create_app`: the loopback HTTP API and the dashboard. It mounts the workbench router in DiAGRI mode. |
| [`dashboard.py`](../../../src/growbridge/dashboard.py), [`web/`](../../../src/growbridge/web) | Browser sessions for the dashboard, and its page, script and stylesheet. `web/tokens.css` holds the design tokens that both pages share. |
| [`web/workbench.html`](../../../src/growbridge/web/workbench.html), [`web/workbench/`](../../../src/growbridge/web/workbench) | The operator console served at `/workbench` in DiAGRI mode: plain ES modules, no build step and no npm package. `main.js` starts it, `router.js` maps the URL hash to a page, `api.js` calls `/wb`, `pages/` has one module per page, `ui/` the shared widgets, `i18n/` the Chinese and English texts and `denials.js` the message for each denial code. The scripts load only from the same origin and write text only with `textContent`. |
| [`mcp_server.py`](../../../src/growbridge/mcp_server.py), [`client.py`](../../../src/growbridge/client.py) | The MCP server over stdio, and the HTTP client it uses to reach the running daemon. |

## The rest of DiAGRI: one package per service

| Package | Owns |
| --- | --- |
| [`archive/`](../../../src/growbridge/archive) | The project archive (`Archive` in `store.py`): append-only records, data snapshots, export, backup, storage pressure. `readings.py` reads a stage's samples in time buckets for the console's chart. It also holds what every service shares: `models.py`, `db.py` (`Database`), `clock.py` (`Clock`) and `ids.py`. |
| [`workflow/`](../../../src/growbridge/workflow) | `WorkflowService`: round and stage state, approvals and history. `TaskBoard` in `tasks.py`: research tasks. `states.py`: the state enums. `listing.py`: read-only queries for the console, such as project summaries and the rounds waiting for a choice. |
| [`control/`](../../../src/growbridge/control) | `ControlService`: the single checkpoint for BLE writes. Write rights in `rights.py`, the action ledger and host registration in `ledger.py`, channel mapping and read-back in `device.py`. |
| [`executor/`](../../../src/growbridge/executor) | `ExecutorEngine`: the deterministic tick that carries out the approved run sheet. Rule evaluation in `rules.py`, clock trust and link outages in `outage.py`. |
| [`observer/`](../../../src/growbridge/observer) | `Observer`: alert rules and the alert book, the notification outbox and channels, daily metrics and reports, run health and heartbeat. |
| [`planning/`](../../../src/growbridge/planning) | Pure functions: experimental-design checks in `design.py`, run-sheet validation in `validate.py`. |
| [`research/`](../../../src/growbridge/research) | The analysis library: statistics, the confirmatory gate, `HoldoutRegistry`, report publishing and the code sandbox. |
| [`agents/`](../../../src/growbridge/agents) | The five model roles: prompts in `roles.py`, the tool registry in `tools.py`, tool handlers in `handlers*.py`, the agent loop, `Dispatcher`, `CallBudget` and the model client in `llm.py`. |
| [`compute/`](../../../src/growbridge/compute) | `ComputeService`: quota checks and job tracking. The `ComputeBackend` protocol. `FirecrestBackend`, unverified against CSC. |
| [`workbench/`](../../../src/growbridge/workbench) | The operator's HTTP routes under `/wb`: sessions, stage control, manual writes and reads in `api.py`; starting and steering a round in `rounds.py`; the read routes of the console (inbox, projects, readings, measurements, history, safety) in `reads.py`. Operator credentials, sessions and the entry decision in `auth.py`. |
| [`sim/`](../../../src/growbridge/sim) | Simulators and fixtures, used by the tests and by `growbridge simulate`. |

Four top-level modules hold the services together:

| Module | Owns |
| --- | --- |
| [`ports.py`](../../../src/growbridge/ports.py) | The contracts: the protocols `ControlPort`, `StagePort`, `WriteTransport`, `SampleSource` and `RecordSink`, and the values that cross them, such as `Actor`, `Denied`, `ActionRequest` and `StageEvent`. |
| [`runtime.py`](../../../src/growbridge/runtime.py) | `build_runtime` creates one SQLite file per owner and wires the services. `Runtime.tick` is the once-a-second loop. `simulate_stage` is the simulated run. |
| [`runtime_agents.py`](../../../src/growbridge/runtime_agents.py) | Builds the role tools and the `Dispatcher` on the runtime's services. Nothing here is reachable from `Runtime.tick`. |
| [`runtime_backup.py`](../../../src/growbridge/runtime_backup.py) | `Backups`: scheduled online backups of the databases. |

## The dependency rule

A service imports the protocols in `ports.py` and the models in `archive/models.py`. It does not import another service's class. `runtime.py`, with `runtime_agents.py` and `runtime_backup.py`, is where the concrete classes are named and each service is handed its collaborators. This is what lets a test give the workflow service a `FakeControl`, or the executor a `FakeClock`, without starting anything else. The reasons behind the split are on [Design decisions](Design-Decisions.md).

```mermaid
flowchart TD
    cli["cli.py<br/>growbridge command"]
    runtime["runtime.py<br/>wiring and tick loop"]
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
    libs["planning/ and research/<br/>pure checks and analysis"]
    contracts["ports.py and archive/models.py<br/>protocols and shared models"]
    bridge["service.py and store.py<br/>the bridge"]
    cli --> runtime
    runtime --> services
    runtime --> libs
    services --> contracts
    libs --> contracts
    workbench -.-> workflow
    agents -.-> workflow
    agents -.-> libs
    control -.-> bridge
    control -.-> libs
    archive -.-> bridge
```

Solid arrows are imports the rule allows. Dotted arrows are the departures listed below.

Besides the two contract modules, every package may import the shared infrastructure: `archive/clock.py`, `archive/db.py`, `archive/ids.py`, `workflow/states.py` (which imports nothing from the package) and `config.py`.

Checked with grep on the working tree, `executor/`, `observer/`, `compute/`, `planning/`, `research/` and `workflow/` follow the rule exactly. The other packages depart from it in these places:

| Where | What it imports | Why it is there |
| --- | --- | --- |
| [`workbench/api.py`](../../../src/growbridge/workbench/api.py), [`workbench/rounds.py`](../../../src/growbridge/workbench/rounds.py), [`workbench/reads.py`](../../../src/growbridge/workbench/reads.py) | `WorkflowService`, `TaskBoard`, `Archive`, `AlertBook`, `ComputeService` (in `reads.py`), and `require_operator` from `workflow/permissions.py` | The workbench is handed the real services and names their classes in its type annotations. `rounds.py` types the call budget with a protocol of its own, so `workbench/` imports nothing from `agents/`. |
| [`agents/dispatch.py`](../../../src/growbridge/agents/dispatch.py) | `TaskBoard` | The dispatcher's task board parameter is typed with the class. |
| [`control/service.py`](../../../src/growbridge/control/service.py), [`control/device.py`](../../../src/growbridge/control/device.py), [`control/pump_guard.py`](../../../src/growbridge/control/pump_guard.py) | `Bridge`, `BridgeError` from `service.py` (`pump_guard.py` imports `Bridge` only) | The control service wraps the bridge; the pump guard arms the edge's pump-off through it. No other DiAGRI package imports it. |
| [`control/refusals.py`](../../../src/growbridge/control/refusals.py) | `protection_sensor_findings` from [`planning/validate.py`](../../../src/growbridge/planning/validate.py) | Approving a safety configuration reuses the run-sheet check of each protection rule's sensor and unit instead of keeping a second copy. |
| [`archive/source.py`](../../../src/growbridge/archive/source.py) | `Store` from `store.py` | The adapter that reads the bridge's sample history into the archive. |
| `agents/handlers_*.py` | Functions and result types from `planning/` and `research/`, and the `archive/snapshot.py` module | The tool handlers call the pure checks and the analysis library directly. |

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
- **Contract.** The `ComputeBackend` protocol: `submit`, `find_by_name`, `status`, `fetch`, `cleanup`, `cancel` and `balance`. `submit` receives the job name `gb-<attempt_id>`, and `find_by_name` must find the job again by that name, so that a lost receipt is reconciled and not resubmitted. Raise `SubmitRejected` when the job was certainly not accepted and `BackendError` when the outcome is uncertain.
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

### A new console page

- **Files.** Add `pages/<name>.js` under [`web/workbench/`](../../../src/growbridge/web/workbench) and a route in `FLAT` or `WITH_ID` in `router.js`; `main.js` loads a page on its first visit. A page builds its elements with the helpers in `ui/dom.js` and sets text with `textContent`. Never use `innerHTML`: a test in `tests/web/` fails the build if a console script does.
- **Texts.** Add every text to both `i18n/zh.js` and `i18n/en.js`; a test requires the same keys in both. A new denial code needs its two messages in `denials.js`.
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
