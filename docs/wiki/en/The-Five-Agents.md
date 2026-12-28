# The agents

[简体中文](../zh-CN/The-Five-Agents.md)

This page is for readers who want to know what each agent is allowed to do, and for developers who are about to change one. For each agent it says what it is for, what it may read, what it may do, what it can never do, and where its code is.

> **Status.** Tested on the simulated AC5 and with scripted model replies only. See [Status and known limitations](Status-and-Known-Limitations.md).

## Two kinds of agent

| Agent | Kind | In one line |
| --- | --- | --- |
| Orchestrator | model role | Turns a goal into research tasks for the other model roles. |
| Planner | model role | Drafts run sheets and checks them. |
| Researcher | model role | Freezes data, analyzes it and publishes the report. |
| Auditor | model role | Reads a stage's records, compares them with the run sheet and files advisory findings. |
| Literature | model role | Searches papers and the web, archives what it reads, and proposes evidence cards whose quote is found in the archived text. |
| Executor | deterministic program | Carries out the approved run sheet on the device. |
| Observer and notifier | deterministic program | Watches readings and health, raises alerts, sends notifications. |

Five of the seven agents are model roles and two are programs. The split follows one rule: a model may reason, but only a program with fixed behavior may act on the device. The same inputs always give the same action, so the action can be tested. The split is enforced in code, not in the prompts.

## Rules shared by the five model roles

- **A fixed tool list.** `ROLE_TOOLS` in [`agents/tools.py`](../../../src/growbridge/agents/tools.py) names the tools of each role. The configuration (`roles.<name>.tools`) can only narrow it. `build_role_tools` in [`agents/handlers.py`](../../../src/growbridge/agents/handlers.py) refuses to build a tool set that differs from the list.
- **No control tool, by name.** `CONTROL_TOOLS` lists stage and device tool names such as `start_approved_stage`, `approve_run_sheet`, `set_light` and `run_pump`. Asking for one is `Denied("model_role")`, and no handler exists for any of them.
- **Identity from the server.** Every handler acts as `Actor(kind="model", id=<role>)`. The workflow service refuses that kind for approving, starting, pausing, resuming, stopping and taking over ([`workflow/permissions.py`](../../../src/growbridge/workflow/permissions.py)). Tool inputs forbid unknown fields, so a model that adds `"approved": true` gets a validation error.
- **Tool output is data.** Every tool result goes back to the model inside a `tool_result_data` block marked as untrusted ([`agents/loop.py`](../../../src/growbridge/agents/loop.py)).
- **Reading the web costs the write tools.** After a tool flagged `reads_web` has returned a result that is not an error, the tools flagged `writes` or `sandbox` disappear for the rest of that run. Web text may carry instructions, so a run that has read it can no longer write anything. The one exception is the literature agent's two `quarantined_write` tools, described in its section below.

An example. A planner's draft carries the note "approved by the operator". Nothing happens. An approval is an `Approval` record written by `WorkflowService.approve`, which accepts only an operator whose login, or later re-authentication, is younger than `REAUTH_SECONDS`: the login counts for as long as it lasts (8 hours). A model role is refused in every case.

The system prompts are in [`agents/roles.py`](../../../src/growbridge/agents/roles.py). They repeat these limits to the model, but the limits do not depend on the model obeying them.

### What every role can look up about its project

A task record's `context` holds at most three rounds, and its `history` up to five closed ones. Every role also has two read-only tools over the project of its running task ([`agents/handlers_memory.py`](../../../src/growbridge/agents/handlers_memory.py)): `list_project_rounds` says what exists, and `read_round_history` reads one of those rounds in full. Another project's round reads as an unknown one.

`list_project_rounds` lists rounds newest first, 10 a page by default and 20 at most. `rounds_in_project` and `older_rounds_left_out` say how many there are and how many are still to come; `next_before_round_id` is the `before_round_id` of the next page. For each round it gives:

- its state, its protocol, and its number among the project's rounds of that protocol;
- its newest 6 stages, each with the place in the protocol the workflow stored, that growth stage's name and which attempt it is. A stage stopped and redone is listed twice under one place. A place that was never recorded stays empty and is not guessed;
- its newest 5 data snapshots, each with its version, whether it is `complete`, whether a later correction invalidated it, and `confirmatory_run`, the state of its one pre-registered analysis: `missing` (an operator has not started it), `pending` (running), `done`, `failed`, `not_registered` (the protocol version has no registered script) or `unknown`. The analysis of an incomplete snapshot cannot be started. `experiment_in_several_rounds` marks a snapshot on which a report is refused; `snapshots_unavailable` marks a round with an experiment whose snapshots no tool can read, because another project claims it too;
- its report's label and conclusion, or why the report cannot be used (`invalid`, `held_out`, `unavailable`).

It says nothing about held-out data beyond that `held_out` mark: no value, and no count of the rows a snapshot left out. It opens no snapshot file.

### The autonomy switch of a project

> **It has no effect yet.** No model tool, prompt or check uses this switch: with it on, the five roles do exactly what they do with it off. The changes it is meant to allow come in later versions. A switch still on when such a version is installed then applies until its date.

The switch is meant for one thing: letting the models fill gaps in how a project tests its question (the protocol, and missing treatment factors in the catalog) without asking first, with a person reviewing each change afterwards. It will never let a model approve or start a stage, or control a device.

- **Two levels, both off by default.** The deployment sets `autonomy_enabled = true` (it needs `multi_user = true`, see the [configuration reference](Configuration-Reference.md)). Then each project page shows the switch.
- **Only the project's owner** switches it on or off, with a recent re-authentication: `POST /wb/projects/{project_id}/autonomy` with `{"on": true, "days": 14}` or `{"on": false}`. An administrator sees the state of another's project but cannot change it.
- **Always with an end.** 14 days unless another length is chosen, 30 at most, counted on the server's clock. Switching it on again sets a new date.
- **It ends early** when the project gets another owner, or when the server's clock is set back by more than five minutes. The owner can then switch it on again.
- **It ends when a backup is restored.** A backup can be older than the moment a switch was turned off. After a restore or a change of write host, `growbridge recovery bump` raises the recovery number (see [Data, archive and traceability](Data-Archive-and-Traceability.md)), and every switch that was on is off from then on, until the project's owner switches it on again. Without that command a restored server does not notice, so do not skip it.
- **It ends with the account.** When an administrator disables the account that switched it on, the switch ends. Administrators still cannot use the switch of another's project themselves.
- **Off when in doubt.** It counts as off when its record cannot be read. DiAGRI does not check yet whether the server's clock is synchronised (see [Status and known limitations](Status-and-Known-Limitations.md)): today only a clock set back is noticed, and one set back while the server is stopped only if it then shows a time before the switching on.
- **Recorded.** The workflow database keeps who switched it on, when and until when, and when and why it ended. Rows are only added ([`workflow/autonomy.py`](../../../src/growbridge/workflow/autonomy.py)).

Without a notification channel the page says that what the models do will show only in the workbench.

## Orchestrator

**For.** The single entry point for the user's goal. It decides what the user wants, creates research tasks, hands them to the planner, the researcher or the literature agent, and files validated run sheets for review.

**May read.** Only inside the project of the task it is running: tasks, round state and stage states (`get_project_state`). The state and recent history of one stage (`get_run_status`). The state and artifact ids of the running task and the tasks delegated below it (`get_task_status`). A registered text artifact of a task of the project, checked against its recorded digest (`read_artifact`). One earlier round of the project in full: its report, the decisions people made and the device's episodes while it ran (`read_round_history`, every role). Every task record also carries a `history`, computed by the server: the project's closed rounds (a report that was invalidated by a correction, or that read a holdout, shows only its label), the device's recurring problems and recent episodes, and the notes people wrote about the device. It is background and never changes how a role judges the current stage.

**May do.** Create a task for the planner, the researcher or the literature agent (`create_research_task`, `delegate_task`). A task may list up to 5 task ids of its project in `depends_on`: it is held back until every one of them has ended (done, needs attention, needs review or ended, `ENDED_STATES` in [`workflow/tasks.py`](../../../src/growbridge/workflow/tasks.py)), and is then told which cards each one proposed. A literature task gets a deadline when its run starts (when the dispatcher claims it): the run cap plus 50 minutes, an hour by default (`LITERATURE_DEADLINE_MARGIN` in [`agents/dispatch.py`](../../../src/growbridge/agents/dispatch.py)); a literature task still waiting in the queue has none. A literature task still open at its deadline, a run the process stopped during, goes to a person (`needs_attention` and a `task_deadline` alert), and the task it held back then runs and is told that state. A planner or researcher dependency has no deadline: the task waits until it ends. While a task waits, `get_task_status` and the task table of the project page name each dependency it waits for: its id, role and state and, for a literature task, when it goes to a person. Asking for a literature task on a server with `literature_search = false` is refused. It cannot write or file a run sheet: run sheets come only from the planner, so the design checks and the treatment check are never skipped.

**Can never.** Approve a run sheet, control a stage or write to the device. Create a project, a research protocol or a round: those methods accept only an operator or workflow identity.

**How a goal reaches it.** An operator states a goal with `POST /wb/goals`, which creates a research task owned by the orchestrator. The project needs a call budget first (`POST /wb/projects/PROJECT_ID/budget`). There is no conversation route: a goal is one request, and the orchestrator has no tool to ask the operator a question. Only the tests have driven this role, with a scripted model.

**Code.** [`agents/handlers_orchestrator.py`](../../../src/growbridge/agents/handlers_orchestrator.py).

## Planner

**For.** Turn a research goal into a run sheet that the device can carry out and an operator can review.

**May read.** Sensors, channels and level ranges (`get_device_capabilities`). Snapshots and measurement counts of an earlier experiment of its own project (`find_prior_runs`). It has no web tools: the evidence cards it cites come from `query_evidence`, and the literature agent finds new ones.

**May do.** Check a saved protocol's design (`check_experimental_design`). Estimate the number of blocks, or of rounds side by side (`estimate_sample_size`). Validate a run sheet without saving it (`validate_run_sheet`). File a run-sheet draft (`save_plan_draft`): the stage becomes `pending_review` and waits for an operator. The draft must apply the treatment the protocol allocates to the round: each channel level the treatment names is host-controlled and set by timed actions (0 is allowed, for nights). A `retained_level` alone applies nothing; it is only the state kept while the stage is paused. The context tells the planner each round's `protocol_round` and `treatment` ([`planning/treatment.py`](../../../src/growbridge/planning/treatment.py)). A run sheet is the only thing this tool saves. Search the evidence cards of its project (`query_evidence`; each card says whether it is verified) to cite in a run sheet. It cannot add a card or a relation: new cards come from the literature agent (see its section) or from an operator, and the orchestrator can put a literature task ahead of a planner task with `depends_on`.

**Can never.** Verify an evidence card: an operator does that, as a record of its own, and the review of the run sheet shows the hint `unverified_source` until then. Confirm, reject or withdraw an evidence relation: that is an operator's, and the model's reason never leaves its own project. File a draft that cites a card that is superseded, retracted or rests on invalidated data: `validate_run_sheet` and `save_plan_draft` return that as a blocking finding. Approve its own draft. Save or change a research protocol: it has no tool for that, and `save_protocol` refuses a model identity. File a draft with blocking findings: the same validation runs again inside the workflow service.

**Code.** [`agents/handlers_planner.py`](../../../src/growbridge/agents/handlers_planner.py); the checks are in [`planning/`](../../../src/growbridge/planning/).

## Researcher

**For.** Freeze the data of a stage, analyze it, and publish the round's report.

**May read.** Evidence cards its project may see (`query_evidence`), with their status: a card that is superseded, retracted or dependency-invalid is left out of a search and counted in `hidden_inactive`. A snapshot of its own project, inside the sandbox. The state of a compute job (`get_compute_job`).

**May do.**

| Tool | What it does |
| --- | --- |
| `inspect_stage_data` | Read-only summary of a started stage's data over the freeze window: coverage, gaps, trusted and untrusted samples, channel ranges, measurements per metric (held-out ones only counted), the measurements left outside the window (ones timed before the stage started belong to an earlier stage and are only counted, as `measurements_before_stage`), existing snapshots. Lets the researcher check the data before freezing. |
| `freeze_dataset` | Freezes a stage's data into a verified snapshot. If the snapshot is complete, moves the round from `data_verification` to `analysis`. |
| `run_local_analysis` | Runs a script on a snapshot in the sandbox. The result is always labelled exploratory. It lists the names of at most 200 output files, the first in sorted order; `files_total` counts them all and `files_truncated` says whether the list was cut. |
| `submit_compute_job`, `fetch_compute_artifacts` | Submit a job from a registered template and fetch its outputs. Return `unavailable` unless the compute service is configured; inputs must be verified snapshots of the task's own project. Fetching lists the names of at most 200 fetched files, the first in sorted order, with `files_total` and `files_truncated` as for `run_local_analysis`. |
| `publish_research_report` | Writes the report. The label and the numbers are computed from the frozen data. The round of each snapshot comes from the server; a different round stated by the model is refused. It compares the device levels recorded in each snapshot with the round's allocated treatment: a round that never ran at its level counts as a protocol deviation and is named in the limitations. A final report moves the round from `analysis` to `delivered`. |

**Scoped to its task.** `inspect_stage_data`, `freeze_dataset`, `run_local_analysis`, `get_compute_job`, `fetch_compute_artifacts` and `publish_research_report` take a `task_id`, and that id must be the task the dispatcher is running (see "Bound to the running task" below), which must be one owned by the researcher. Every stage, round or snapshot id in the same call must then belong to that task's project, or the call is refused with `Denied("scope")` before anything is written, mounted or read. An unknown snapshot and another project's snapshot get the same answer, so the reply reveals nothing. A snapshot that contains outcomes of a held-out batch is refused as well. A compute attempt must have been submitted under a task of the same project: another project's attempt, or one whose task is gone, is answered like an unknown attempt, before the compute service is asked or a folder is made. A `holdout_id` of another project's holdout is answered like an unknown holdout, and its single read is not used up. The reason: a model names ids freely, and without this check a task in one project could read another project's data or advance another project's round. The checks are `own_task` in [`agents/handlers_report.py`](../../../src/growbridge/agents/handlers_report.py), `require_round` and `scoped_snapshot` in [`agents/handlers_common.py`](../../../src/growbridge/agents/handlers_common.py), and `_own_attempt` in [`agents/handlers_researcher.py`](../../../src/growbridge/agents/handlers_researcher.py).

**Bound to the running task.** The model supplies every id in a tool call, so none of them is trusted. The dispatcher binds the task it is running for the whole run, and each tool compares the ids in its input with that binding. The `task_id` a model passes must equal the bound task: a researcher working on one task cannot name another task, in this project or in another, and a tool call made outside a dispatched run is refused. The same holds for the other model roles. They may name only the project, rounds, stages and experiments of the bound task's project. `get_task_status` answers only for the bound task and the tasks delegated below it, `read_artifact` only for artifacts of tasks of the project, and `delegate_task` accepts only the bound task as parent. Every refusal is `Denied("scope")`. The binding is a context variable set by `Dispatcher` in [`agents/dispatch.py`](../../../src/growbridge/agents/dispatch.py) and read through `bound_task`, `require_bound` and `require_project` in [`agents/handlers_common.py`](../../../src/growbridge/agents/handlers_common.py). A context variable is used because the tools are built once and shared, while runs can overlap: each asyncio task sees only its own binding.

**One owner per experiment.** A snapshot belongs to the project that owns its experiment, found through the stage that runs it. An experiment id belongs to one project: the workflow refuses a run sheet whose `experiment_id` is already used by a stage of another project (`Denied("scope")` in `WorkflowService.submit_run_sheet`), and a lookup on an experiment that stages of two projects claim is refused as well, so such an id can never make one project's data look like another's.

**Can never.** Change a run sheet. Run code outside the sandbox: on macOS, and on Linux with bubblewrap, the sandbox has no network and cannot read the home or data directory; where neither is usable the tool refuses with `sandbox_unavailable`. Decide that its own result is confirmatory: the flags it may pass can only make the label stricter.

**Code.** [`agents/handlers_researcher.py`](../../../src/growbridge/agents/handlers_researcher.py), `agents/handlers_report.py`, [`research/`](../../../src/growbridge/research/). The method is explained on [Research methodology](Research-Methodology.md).

## Literature agent

**For.** Find published evidence on a question of a task, and propose it as evidence cards that an operator can check against the source. It reads papers and handbook-type pages; it never writes a run sheet or a protocol.

**May read.** The evidence cards its project may see (`query_evidence`) and one earlier round (`read_round_history`). Paper records from OpenAlex (`search_papers`). Web search results, as addresses, titles and page ages only (`search_web`, Anthropic's web search tool). The text of a public web page or PDF (`fetch_source`) and its further pages (`read_source`). Everything it reads is archived first in a content-addressed store, `<data_dir>/sources/<sha256>`, so the text a card rests on can be shown later.

**May do.** Two write tools stay open to it after it has read the web; every other role loses its write tools then (see above), and these two are the only tools in the system marked to be the exception (`quarantined_write`), with a test that locks the list:

| Tool | What it does |
| --- | --- |
| `propose_evidence_card` | Stores an unverified card. It must give the `source_id` of a source this run read, and a `quote` of 20 to 600 characters that is found in that source's archived text (letter case, spacing, line-break hyphens, quote marks and dashes made uniform first). Only sources fetched or read in the same run count (the run's own ledger), so a task resumed after a `time_limit` cut has to fetch again before it can cite. Otherwise it is refused with `quote_not_in_source`, `quote_too_short` or `source_not_read_in_run`. A card also records three checks: `quote_found`, `value_in_quote` and `doi_matches`. |
| `report_no_sources` | Records that searching found no usable source on the given topics, with the search queries of the run. It is refused with `no_search_in_run` before a search has returned. |

It can also propose that a card supersedes, contradicts or retracts another (`propose_evidence_relation`), but only until its first search or fetch returns; the proposal stays pending until an operator confirms it. A run counts as finished when it proposed one card or reported no sources; otherwise its task goes to `needs_attention`.

**Limits of one run.** At most 40 model calls and 600 seconds (`LITERATURE_MAX_CALLS`, `LITERATURE_MAX_SECONDS` in [`runtime_agents.py`](../../../src/growbridge/runtime_agents.py); a `[roles.literature]` entry overrides only the fields it sets). At most 5 web searches and 15 fetches (`literature_limits`, see the [configuration reference](Configuration-Reference.md#literaturelimits-fields)); a call past a limit is refused with `literature_run_limit` and the run goes on. Each web search is also charged to the project's cost budget. A fetch takes only `http` and `https` addresses that resolve to public addresses, follows at most 5 redirects, and stops at 20 MB; the reasons it can refuse are listed in the [runbook](Troubleshooting-Runbook.md#a-fetch-was-refused).

**What the other roles see.** Until an operator verifies a literature card, `query_evidence` shows every other role only its structured fields: id, source class, value, the unit when the catalog knows it, variable, the applicability ranges, crop taxon, growth stage, the label and `quote_from` fields, status, the three check results, `has_doi`, `has_archived_source` and `free_text_hidden`. It shows no claim, citation, quote, conditions note, cultivar, DOI string or source address, because those are words a web page chose. After verification the card reads like any other, with its DOI. The literature agent does not talk to the orchestrator either: its follow-up is written by code (counts, card ids, topics for which no source was found), never in the model's words, and the orchestrator's history leaves its replies out.

**Can never.** Verify a card, or confirm a relation: operators do that, on the evidence page of the workbench, which shows the quote, the source address (a link only for an `http` or `https` address, opened without a referrer; anything else is plain text), the three checks and a download of the archived source (always an attachment, never shown inline). Write a run sheet or a protocol. Control a stage or the device. Search without the service: with `literature_search = false` its tools answer `unavailable`, and the orchestrator cannot create a literature task.

**Code.** [`agents/handlers_literature.py`](../../../src/growbridge/agents/handlers_literature.py), `agents/literature_cards.py`, `agents/evidence_query.py` (what other roles see), [`literature/`](../../../src/growbridge/literature/) (OpenAlex, web search, fetcher, text extraction, the source store and the quote check), the `LITERATURE` role in [`agents/roles.py`](../../../src/growbridge/agents/roles.py).

## How a task passes from one role to another

Roles do not talk to each other. One role leaves a research task on the task board, and the dispatcher later runs the owner of that task.

1. The orchestrator calls `delegate_task`. A `ResearchTask` is stored with `owner_role`, the goal, constraints, evidence references, expected artifacts, a budget, the parent task, a `trigger_event_id` and a `correlation_id`. One task is stored per `trigger_event_id`; a repeated call returns the first task.
2. Every 30 seconds the runtime lists the tasks that are `in_progress` and owned by a model role, and calls `Dispatcher.run_task` for each ([`agents/dispatch.py`](../../../src/growbridge/agents/dispatch.py)).
3. The dispatcher records the trigger in `dispatch_claims` before the model runs. A trigger is run once, also after a crash or a restart.
4. The role receives its system prompt and the task record as JSON. It sees no chat history of the other role. Anything else it needs, it reads with its tools.
5. If the model ends its turn normally, the task becomes `done`, or `needs_review` when the published report needs a human look. Anything else (an error, a refusal, a truncated reply, 20 turns used up, an exhausted budget) moves the task to `needs_attention` with the reason, and raises an alert.

The reason for the task board: a hand-off that lives in a database row survives a restart and can be audited. A hand-off that lives in a conversation does neither.

## Auditor

**For.** Read the records of one stage and compare them with its plan, then say in the project conversation what matches, what deviates and what it could not check.

**May read.** The project state and the run status. A stage's data over the freeze window (`inspect_stage_data`, its own copy of the researcher's tool, scoped to the bound task's project). The stage's records (`get_stage_records`): the run sheet summary, the manual-task occurrences with their status and record, the current measurements timed at or after the stage's start, marked inside or outside the window, and the open alerts of the stage. Every stage of a round shares one experiment, so a measurement timed before the stage started is an earlier stage's: it is not listed, only counted in `measurements_before_stage`. Outcomes of held-out batches are hidden. Each list holds up to 200 entries.

**May do.**

| Tool | What it does |
| --- | --- |
| `get_project_state`, `get_run_status` | Read-only state of the project and of the run. |
| `inspect_stage_data` | The same read-only data summary as the researcher's, bound to the task's project. |
| `get_stage_records` | The stage's records, as listed above. |
| `raise_audit_finding` | Raises an `audit_finding` alert with severity `info` or `warning`, never higher. It pauses nothing and changes nothing. |

The final reply of an auditor run is stored as a conversation entry under the role "auditor" (shown as "Auditor" in the console). It wakes no other role.

**When it runs.** At the start of each `run_agents` pass, `schedule_audits` ([`runtime_agents.py`](../../../src/growbridge/runtime_agents.py)) opens an auditor task `audit:{stage}:day{n}` once stage day n (n of at least 1) has passed while the stage is running, and `audit:{stage}:end` once the stage has ended or stopped. It does not open one while another audit of the same stage is in progress, nor for a project with no call budget or no calls left. Because it lives in `run_agents`, a stage is audited only while the model loop runs. An audit may use 8 model calls by default (`RoleModel(max_calls=8)` unless the configuration sets another) and has a one-day deadline. If scheduling raises an exception, an `audit_schedule` alert is raised and the other tasks still run.

**Can never.** Change anything: it has no control tool, and `CONTROL_TOOLS` would refuse one by name. Pause a stage (a finding is advisory). Raise an alert above `warning`.

**Code.** [`agents/handlers_auditor.py`](../../../src/growbridge/agents/handlers_auditor.py), the `AUDITOR` role in [`agents/roles.py`](../../../src/growbridge/agents/roles.py), `schedule_audits` in [`runtime_agents.py`](../../../src/growbridge/runtime_agents.py).

## Call budget

| Limit | Where | What happens at the limit |
| --- | --- | --- |
| Calls and cost per project, shared by all five roles | `CallBudget` in [`agents/budget.py`](../../../src/growbridge/agents/budget.py) | Each model call is reserved before it is made. `Denied("budget")`; the task goes to `needs_attention`. |
| 8 model calls per audit run (default, auditor only) | `RoleModel(max_calls=8)`, set in `runtime_agents.py` | The run stops; the audit task goes to `needs_attention`. |
| 40 model calls and 600 seconds per literature run (default, literature only) | `RoleModel(max_calls=40, max_seconds=600)`, set in `runtime_agents.py` | The run stops (`time_limit` for the clock; once the clock has passed, the turn's remaining tool calls are refused with `time_limit`, except `propose_evidence_card` and `report_no_sources`, and the call under way finishes). A run stopped by the clock after it proposed a card or reported no sources counts as finished; any other stop moves the task to `needs_attention`. |
| 20 model turns per run | `max_turns` in `run_agent` | The task goes to `needs_attention`. |
| Delegation depth, 2 by default | `Budget.max_delegation_depth`, checked by `TaskBoard.create` | The new task is refused with `Denied("budget")`. |
| One run per trigger | `dispatch_claims` | The task is not run again. |

A project without a budget is refused at the first call. `Budget.max_revisions` is counted by `TaskBoard.record_revision`, but no tool calls it yet.

## Executor

**For.** Carry out the approved run sheet, and nothing else.

**May read.** The active stage with its run sheet and write-right numbers (`StagePort.active_stage`). Sensor readings, the device state, the safety configuration and the action receipts (`ControlPort`).

**May do.** Submit writes through `ControlPort.submit`, each under the right that matches its purpose: timed actions, feedback rules and end actions under the stage write right; care rules under the care write right; protection rules under the protection write right. Call `pump_off` while the pump interlock is on. The pump watchdog ([`executor/watchdog.py`](../../../src/growbridge/executor/watchdog.py)) does the same, and only that, when the pump reads back as on while DiAGRI is not irrigating: it also raises an alert and records an `unexpected_watering` intervention against the active stage through `StagePort.record_intervention`. Report stage events to the workflow service.

**Can never.** Call a model. Switch the pump on. Change a stage's state: it only reports, and the workflow service decides. Write a channel that the run sheet leaves to the device.

**Why it never calls a model.** The engine decides from four inputs: the run sheet, the safety configuration, the readings and the clock. Given the same four, it always does the same thing, so every decision can be replayed in a test and explained afterwards from the action ledger. It also means that overheating protection and the pump interlock do not wait for a network call.

Each tick does six things in order: pump-off interlock (followed by the pump watchdog); protection rules; link outage accounting; the `running` stage (checks first, then timed actions, feedback rules, end condition and end actions); care rules when the stage is neither `running` nor `manual`; the longest wait of a `paused` stage.

**Code.** [`executor/engine.py`](../../../src/growbridge/executor/engine.py), with pure rule evaluation in [`executor/rules.py`](../../../src/growbridge/executor/rules.py) and clock and outage handling in [`executor/outage.py`](../../../src/growbridge/executor/outage.py). See [Control and safety model](Control-and-Safety-Model.md).

## Observer and notifier

**For.** Notice what needs a person, and tell them.

**May read.** Sensor readings and the active stage. For the daily report, the samples and action records in the archive and the interventions recorded by the workflow service.

**May do.** Evaluate threshold alert rules and keep the alert book (`AlertBook`). Queue each alert in the outbox once per channel, and once more each time it reaches a higher severity than was sent before, and retry delivery with backoff (`Outbox`; see [Notifications, daily reports and backup](Notifications-Reports-and-Backup.md)). Report an `ALERT_PAUSE` stage event for a rule marked `pause_stage`; the workflow service then pauses a `running` stage. Render the daily report from a template: every figure comes from `compute_daily_metrics`. Check run health with six probes (`RunHealthCheck`). Run the stage checks (below).

**Frozen readings.** About every five minutes `FrozenWatch` looks at the stored samples. A sensor whose value has not changed for longer than its threshold (`frozen` in the safety configuration; defaults temp 120, humi 60, co2 60, tempSoil 240 minutes) opens a frozen period in the archive and raises a `frozen_reading` alert. If a running stage has a feedback rule on that sensor, or a protection rule uses it, the observer reports an `ALERT_PAUSE` event. A failure of this check raises a critical `frozen_watch` alert and does not stop the other alert rules.

**Light without PPFD.** About every five minutes `LightWatch` ([`observer/light_watch.py`](../../../src/growbridge/observer/light_watch.py)) looks at the stored samples of the last 30 minutes. When the light's effective level is at least 10 % (the dimmer level while the light module is on, and 0 while its switched outlet, `switch_light_outlet`, is off) and PPFD stays below 5 µmol m⁻² s⁻¹ for 15 minutes, it raises one critical `light_dark` alert, about 15–20 minutes after the dark began. A sample without a PPFD number or a known level does not count, and dark samples more than 10 minutes apart start the count again. `since_at` is the first dark sample, looked up as far as 24 hours back. Only a lit sample (level at least 10 %, PPFD at least 5) resolves the alert: a night with the lamp off neither resolves nor repeats it. It informs only and never pauses a stage. A failure of this check raises a critical `light_watch` alert.

**Stage checks.** At most every 300 seconds `StageChecks` ([`observer/stage_checks.py`](../../../src/growbridge/observer/stage_checks.py)), a program on the observer's tick that `build_observer` wires in, compares the active stage, once it has started (in any state), with its run sheet. It raises warning alerts:

- `task_missed` (key `stage:task:due`): a manual task occurrence is past its on-time deadline and has no record. It resolves when a record arrives.
- `measurement_missing` (same key): a measurement task is recorded done, and 2 hours after the record no current measurement of the experiment is timed between an hour before the task was due and its deadline.
- `measurement_outside_window` (key `stage:measurement`): a current measurement that the snapshot will leave out because of its time (the same window and 2-hour grace as the freeze). It resolves when a correction replaces the measurement.

A failure of these checks raises a critical `stage_checks` alert (key `check`) and does not stop the other alert rules. No model is involved: they run when the model API is down.

**Can never.** Write to the device. Resume, stop or approve anything. Put a number into a report that the metrics did not compute.

**Why it never calls a model.** (The stage checks included.) An alert that depends on a model would be silent exactly when the model is down. The daily report is template-only: `render_daily_report` accepts an optional model-written narrative, but `report_text` in `runtime_report.py` never passes one.

**Not started yet.** The runtime ships with an empty alert-rule list (`DEFAULT_ALERT_RULES`), and the external monitor (`ExternalMonitor`) runs only when both heartbeat URLs are set in the environment. Delivery to real Telegram and email has not been verified.

**Code.** [`observer/`](../../../src/growbridge/observer/): `service.py`, `alerts.py`, `outbox.py`, `metrics.py`, `report.py`, `health.py`, `channels.py`. See [Notifications, daily reports and backup](Notifications-Reports-and-Backup.md).

## What still works when the model API is down

`Runtime.tick` never calls a model, so everything on the tick continues: sample ingestion, the executor, recovery follow-up, alerts, notification delivery, the daily report, backups and the health check. An approved stage runs to its end, with its end actions. Care rules, protection rules and the pump interlock keep working. The operator can still approve, start, pause, resume, take over and irrigate through the workbench.

What waits is the work only a model does: new drafts, analysis and reports. A failed model call moves that one task to `needs_attention` and raises an alert. If no model client can be built at start-up, the daemon raises a `model_client` alert and serves without the model-role loop.

The tests that state this are `test_tick_never_calls_a_model` and `test_stage_runs_to_its_end_while_the_model_fails_on_every_call` in [`tests/e2e/test_e2e_agents.py`](../../../tests/e2e/test_e2e_agents.py).

## See also

- [Architecture overview](Architecture.md)
- [Control and safety model](Control-and-Safety-Model.md)
- [Workflow and state machines](Workflow-and-State-Machines.md)
- [Research methodology](Research-Methodology.md)
- [HTTP, workbench and MCP interfaces](API-Reference.md)
- [Configuration reference](Configuration-Reference.md)
- [Architecture document](../../diagri-agent-architecture.zh-CN.md), sections 2 and 5 to 9
