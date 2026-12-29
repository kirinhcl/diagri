# Configuration reference

[简体中文](../zh-CN/Configuration-Reference.md)

This page is for anyone who installs or operates DiAGRI. It lists every field of the configuration file, the checks made when the file is loaded, and the values that come from the environment and are never in the file.

The fields are `Settings` and `RoleModel` in [`config.py`](../../../src/growbridge/config.py). On this page "bridge-only mode" means `auto_research = false`, which is the default.

## The file

| Item | Value |
| --- | --- |
| Format | TOML |
| Default path | `~/.config/spiderfarmer-growbridge/config.toml`, from `default_config()` |
| Another path | `growbridge --config /absolute/path/to/config.toml <command>` |
| Read by | every command except `init`, `scan` and `simulate` (see [CLI reference](CLI-Reference.md)) |
| Unknown keys | refused: `Settings` and `RoleModel` both set `extra="forbid"` |

## `Settings` fields

There are 46 fields. "Required" means the field has no default. The last column says whether the field has an effect only in DiAGRI mode.

| Field | Type | Default | Allowed values | What it does | DiAGRI only |
| --- | --- | --- | --- | --- | --- |
| `device` | string | `""` (required when neither `devices` nor `chambers` is set) | any string; must match a configured entry when `devices` or `chambers` is set | Address or UUID of the AC5, as `growbridge scan` printed it on this machine. Defaults to the first configured device when `devices` or `chambers` is set. | no |
| `token` | string | required | at least 24 characters | Bearer token of the bridge HTTP API. The CLI and the MCP server read it from this file. In DiAGRI mode it can read and cannot write. | no |
| `data_dir` | path | required | any path; `~` is expanded | Directory for the databases, `daemon.lock` and `host_id`. | no |
| `port` | integer | `8766` | 1024 to 65535 | Port of the listener on `127.0.0.1`. In DiAGRI mode a request is on the overlay entry only if it arrived on this port. | no |
| `controls_enabled` | boolean | `false` | `true`, `false` | Allows writes to the device. While `false`, the bridge API answers 409 and the control service refuses with `controls_disabled`. `start_stage`, `resume_stage` and `handback` are refused with `controls_disabled` too when the run sheet needs device writes (a handback leaves the stage in `manual`), a stage that is refused keeps raising the critical alert `write_refused`, and a pause that would end by itself stays paused. | no |
| `auto_irrigation` | boolean | `false` | `true`, `false` | With `controls_enabled`, lets a run-sheet irrigation task marked `automatic` start the pump at its time. While `false`, a run sheet with such a task is refused at `start_stage`, `resume_stage` and `handback` with `auto_irrigation_disabled`. | no |
| `stale_seconds` | number | `20` | 5 to 120 | Age in seconds after which the latest sample counts as stale (`health.stale`). Ordinary writes need fresh data. | no |
| `max_pump_seconds` | number | `5` | more than 0, at most 60 | Longest pump run in seconds, for `POST /pump` in bridge-only mode and `POST /wb/irrigation` in DiAGRI mode. It also limits planned irrigations: the run-sheet check blocks one longer than this (`irrigation_too_long`). Changing it changes the device capabilities: a stage approved before goes on only after an operator confirms a renewed approval (`capabilities_changed`, `renewable`), which is refused while its run sheet still plans a longer irrigation. | no |
| `pump_cooldown_seconds` | number | `60` | 0 or more | Shortest time in seconds between two pump runs. | no |
| `pump_outlet` | integer | `4` | 1 to 5 | Outlet the pump is plugged into. | no |
| `light_outlet` | integer | `1` | 1 to 5 | Outlet of the light. | no |
| `switch_light_outlet` | boolean | `false` | `true` or `false` | The light's mains plug is in `light_outlet`, and DiAGRI switches that outlet with the light: on when the light is set above 0, off at 0. Readings count the light as 0 while that outlet is off. Turning it on or off changes the device capabilities, so a stage approved before goes on with its run sheet only after an operator confirms a renewed approval when resuming or handing it back (`capabilities_changed`, `renewable`). Leave it off unless the light's plug is in that outlet and nothing else is. | no |
| `exhaust_outlet` | integer | `2` | 1 to 5 | Outlet of the exhaust fan. | no |
| `exhaust_min_level` | integer | `0` | 0 to 100 | The lowest level the controller runs the exhaust at; `0` means none. A level from 1 up to it is never planned or sent: the run-sheet check blocks it (`level_below_minimum`), the control layer refuses it before anything is sent, the planner, the forms and the device panel are told, and the idle `exhaust` must be 0 or at least this. 0 (off) is always allowed. The SF-GGS-PS5 runs its blower at 25 when written 20, so set `25` there. Changing it changes the device capabilities: a stage approved before goes on only after an operator confirms a renewed approval (`capabilities_changed`, `renewable`), which is refused while its run sheet still sets the exhaust below the minimum. | yes |
| `max_request_body_bytes` | integer | `1048576` | 65536 to 16777216 | Largest HTTP request body in bytes that any route accepts. A larger one is refused with 413 and `body_too_large` before the route runs. | no |
| `fan_outlet` | integer | `3` | 1 to 5 | Outlet of the circulation fan. | no |
| `retention_days` | integer | `30` | 1 to 365 | Days of samples the daemon's sample store keeps. In DiAGRI mode only samples already copied to the project archive are deleted. | no |
| `export_max_run_output_bytes` | integer | `200000000` | more than 0 | Largest total size in bytes of one analysis run's output files in a result export. Larger outputs are left out and the export's README says so. | yes |
| `export_max_bytes` | integer | `1000000000` | more than 0 | Largest size in bytes of one result export zip. A larger export is refused with `export_too_large`. | yes |
| `ble_ssh_host` | string | `""` | empty, or `[user@]host` made of letters, digits and `_.@:-` | When set, the daemon reaches the AC5 through a Linux edge device (for example a Raspberry Pi) over SSH instead of this machine's Bluetooth; the edge runs `python -m growbridge.remote_ble`. Empty keeps the local radio. | no |
| `ble_ssh_python` | string | `""` | an absolute path on the edge device; must be set when `ble_ssh_host` is | Python interpreter on the edge device that has GrowBridge installed. | no |
| `ble_ssh_identity` | path or unset | unset | any path; `~` is expanded | SSH private key for the edge device. It is provisioned separately (the split installer does this); the daemon never creates one. | no |
| `ble_ssh_known_hosts` | path or unset | unset | any path; `~` is expanded | Known-hosts file that pins the edge device's host key. The connection always uses strict host-key checking. | no |
| `auto_research` | boolean | `false` | `true`, `false` | Switches the daemon to DiAGRI mode: the runtime and the workbench routes start, the three bridge write routes answer 403, and the MCP server offers its read tools only. | it is the switch |
| `multi_user` | boolean | `false` | `true`, `false` | With `auto_research`, turns on accounts with roles, greenhouse locks, project owners and per-operator visibility in the workbench (see [Multi-user](#multi-user)). Off, the workbench behaves as before. | yes |
| `autonomy_enabled` | boolean | `false` | `true`, `false`; `true` needs `multi_user = true` | Shows the owner of each project a switch that is meant to let model roles fill gaps in its research design by themselves, for 1 to 30 days. **The switch has no effect yet: no model tool uses it.** Off, there is no switch and no route for it. Recommended: leave it off until a version adds the changes it allows. Turning it off and on again brings back the switches whose date has not passed. Before going back to an older version, take this key out of the file: that version refuses unknown keys and does not start. See [the autonomy switch of a project](The-Five-Agents.md#the-autonomy-switch-of-a-project). | yes |
| `greenhouses` | list of tables | `[]` | each `{id, name, device_id}`, optionally `idle`; `id` is `[a-z0-9][a-z0-9-]{0,31}`; ids and devices unique; `device` must be one of them | The greenhouses operators can lock. Empty means one greenhouse, `gh-01`, for `device`. | yes |
| `devices` | list of `DeviceConfig` tables | `[]` | each `{id, kind="ac5", profile="full-climate", without=[], name?, greenhouse_id?, idle?, ...}`; cannot be set together with `chambers`; `id` values must be unique after case-insensitive storage-path normalization | Multi-device runtime configuration. Empty keeps the single-device (N=1) layout. With more than one entry, each device gets its own isolated `DeviceCell` and `data_dir/devices/<id>/` directory. | yes |
| `chambers` | list of `DeviceConfig` tables | `[]` | same schema as `devices`, with `kind` defaulting to `"simulated"`; cannot be set together with `devices` | Shorthand for multi-chamber simulated setups. Each entry without an explicit `kind` runs on a simulated chamber transport with isolated per-chamber storage and runtime state. | yes |
| `idle` | table | none | `light` 0–100, `exhaust` 0 or `exhaust_min_level` to 100, `fan` 0–10; never `pump` | Idle levels of the one implicit greenhouse when `greenhouses` is empty (with registered greenhouses, set `idle` on each). See [Multi-user](#multi-user). | yes |
| `lan_hosts` | list of strings | `[]` | host names or addresses; a port is ignored | Addresses of the LAN entry. They join the trusted hosts and the allowed browser origins. | yes |
| `overlay_hosts` | list of strings | `[]` | host names or addresses; a port is ignored | Addresses of the overlay entry. They join the trusted hosts and the allowed browser origins (as `https://`). | yes |
| `lan_bind` | string | `""` | an address of this machine | Address the LAN listener binds to. The listener starts only when `lan_bind` and `lan_port` are both set. | yes |
| `lan_port` | integer or unset | unset | 1024 to 65535 | Port of the LAN listener. A request is on the LAN entry only if it arrived on this port with a `Host` in `lan_hosts`. Unset means there is no LAN entry. | yes |
| `report_time` | string | `"08:00"` | 24-hour `HH:MM`, `00:00` to `23:59` | Local time from which the daily report of the day before is produced. A report is produced only while a stage is active. | yes |
| `report_timezone` | string | `"UTC"` | an IANA time zone name known to the host | Time zone of `report_time` and of the report dates. It is also the zone in which the operator console shows and takes times (served as `timezone` by `GET /wb/me`). An unknown name is refused on load. | yes |
| `roles` | table of `RoleModel` | `{}` | keys are role names | Model configuration of each model role. While it is empty, `serve` builds no model client and no model role runs. | yes |
| `ncbi_lookup` | boolean | `true` | `true`, `false` | Lets the setup guide check species names against NCBI Taxonomy. Only a scientific name is sent, never project text. `false` turns the lookup off. | yes |
| `ncbi_email` | string or unset | unset | an email address | Sent to NCBI as the `email` parameter of a lookup, and to OpenAlex as the `mailto` parameter of the literature agent's paper search, only when set, so either can reach the operator. Unset, no email leaves the machine. | yes |
| `literature_search` | boolean | `true` | `true` or `false` | Lets the literature agent search OpenAlex for papers, run a web search (Anthropic's web search tool; each search is charged to the project's cost budget) and fetch public web pages and PDFs. Only the search words and the page addresses leave the machine. `false` turns these tools off: they answer that the service is not set up. | yes |
| `literature_limits` | table of `LiteratureLimits` | the defaults below | see [`LiteratureLimits` fields](#literaturelimits-fields) | Per-run limits of the literature agent's web tools, written as a `[literature_limits]` table. | yes |
| `model_trace` | boolean | `false` | `true` or `false` | Write a complete JSONL trace of every model role run under `<data_dir>/model_traces` (private directories, mode 0700; files mode 0600). Off means no trace and no change to any run. | yes |
| `backup_dir` | path or unset | unset | any path; `~` is expanded | Directory for the SQLite online backups. While unset there are no backups and the runtime raises a `backup_unconfigured` warning alert at start. | yes |
| `backup_interval_seconds` | number | `21600` | 60 or more | Seconds between two backups. | yes |
| `compute_templates_dir` | path or unset | unset | a directory holding `*.json` files; `~` is expanded | One reviewed job template (`JobTemplate`) per JSON file. With `compute_member` and the seven `FIRECREST_*` variables it turns the compute service on. Every file is validated at start; a bad one stops `serve` and the message names the file. | yes |
| `compute_member` | string or unset | unset | at least 1 character | The CSC account name under which the researcher role's jobs are submitted. | yes |

**`model_trace` holds clear text.** A trace has the system prompts, the user's messages, web content the researcher read, the model's thinking and the full result of every tool. Its first line also holds the non-secret settings of the run, every setting in this table except `token` (host lists, greenhouse ids and the role configurations included), so that `trace replay` can run under them. It is off by default. A trace is not in a backup (backups copy only the SQLite databases) and not in the training-dataset export. DiAGRI never deletes a trace: turn `model_trace` off after you have found what you were looking for, and delete old traces by hand. A trace that cannot be written never changes or stops the run. File names and use: [A model run went wrong: use its trace](Troubleshooting-Runbook.md#a-model-run-went-wrong-use-its-trace).

The exact pattern of `report_time` is:

```text
^([01]\d|2[0-3]):[0-5]\d$
```

A host that appears in both `lan_hosts` and `overlay_hosts` belongs to neither entry (`entry_for` in [`workbench/auth.py`](../../../src/growbridge/workbench/auth.py)).

## `RoleModel` fields

There are 10 fields. Each key of `roles` holds one `RoleModel`, written as a `[roles.<role>]` table. All of them matter in DiAGRI mode only.

| Field | Type | Default | Allowed values | What it does |
| --- | --- | --- | --- | --- |
| `provider` | string | `"anthropic"` | `"anthropic"` | Model provider. `AnthropicClient` is the only client in the code. |
| `model` | string | `"claude-opus-5-5"` | any string | Model name sent with every request of the role. Only the default model has a built-in price (`DEFAULT_PRICE` in [`agents/llm.py`](../../../src/growbridge/agents/llm.py)); any other model is refused on load unless `input_per_mtok` and `output_per_mtok` are set. |
| `effort` | string | `"medium"` | `low`, `medium`, `high`, `xhigh`, `max` | Sent with every request as `output_config.effort`. |
| `max_tokens` | integer | `16000` | 256 to 64000 | `max_tokens` of every request. |
| `max_calls` | integer | `20` | 1 or more | Most model calls in one run of the role (`max_turns` of `run_agent` in [`agents/loop.py`](../../../src/growbridge/agents/loop.py)). A run that reaches it stops with `max_turns` and its task moves to `needs_attention`. The project call budget ([`agents/budget.py`](../../../src/growbridge/agents/budget.py)) applies as well. |
| `max_seconds` | number or unset | unset | more than 0, at most 3600 | Most wall-clock seconds of one run of the role. Once it has passed, the remaining tool calls of the current turn are refused with `time_limit` without running (the call under way finishes; a deliverable of the role that stays on the machine, such as a literature card or a plan draft, still runs), no further model call is made and the run stops with `time_limit`; its task moves to `needs_attention`, except that a role whose task needs a deliverable and has already delivered finishes instead. Unset means no limit. A replay does not read the clock: it ends at the model call where the recorded run ended, and a tool call the record shows refused for `time_limit` is refused again without running. |
| `tools` | list of strings | `[]` | tool names of the role (see [API reference](API-Reference.md#model-role-tools)) | Narrows the tools of the role. Empty means every tool the role may use. A control tool or a tool of another role is refused with `model_role` when the role runs, and the task moves to `needs_attention`. |
| `data` | list of strings | `[]` | any strings | Checked on load. No code reads it: it does not restrict what a role can read. |
| `input_per_mtok` | number or unset | unset | 0 or more | Price of `model` in USD per million input tokens, used for the cost budget. Set it together with `output_per_mtok`. Required when `model` is not the default model. |
| `output_per_mtok` | number or unset | unset | 0 or more | Price of `model` in USD per million output tokens. Set it together with `input_per_mtok`. |

The setup guide reads the `[roles.guide]` entry; without it the guide uses effort `low` and `max_tokens` 8192. Each guide model call is limited to 90 seconds and is not retried. The guide is not a role of the dispatcher: it never runs as a task.

Role names that are read by the dispatcher are `orchestrator`, `planner`, `researcher`, `auditor` and `literature` (`ROLE_TOOLS` in [`agents/tools.py`](../../../src/growbridge/agents/tools.py)). Other keys pass validation and are ignored. When `roles` has at least one key, a role that is not listed runs with the defaults above, except the auditor, whose default is the default model with at most 8 model calls per audit (`AUDIT_MAX_CALLS`); a `[roles.auditor]` entry overrides only the fields it sets, so an entry without `max_calls` keeps the 8. The literature agent's default is the default model with at most 40 model calls and 600 seconds per run (`LITERATURE_MAX_CALLS`, `LITERATURE_MAX_SECONDS`); a `[roles.literature]` entry overrides only the fields it sets (an empty entry, or one that sets only `effort`, keeps the 40 calls and the 600 seconds) (`make_dispatcher` and `literature_role` in [`runtime_agents.py`](../../../src/growbridge/runtime_agents.py)).

Migration: a `[roles.planner]` entry whose `tools` list names a removed tool (`lookup_crop_conditions`, `search_and_verify_sources`, `propose_evidence_card`, `propose_evidence_relation`) makes every planner run fail with `tool_not_allowed`; remove those names from the list.

## `LiteratureLimits` fields

There are 6 fields. `literature_limits` holds one `LiteratureLimits`; a value out of range, or a key that is not listed, is refused on load. Each limit counts within one run of the literature agent; a call past it is refused with `literature_run_limit` and the run goes on.

| Field | Type | Default | Allowed values | What it does |
| --- | --- | --- | --- | --- |
| `web_searches_per_run` | integer | `5` | 1 to 20 | Most web searches (`search_web`) in one run. A failed search counts too. |
| `fetches_per_run` | integer | `15` | 1 to 50 | Most page fetches (`fetch_source`) in one run. A refused fetch counts too. |
| `max_source_bytes` | integer | `20000000` | 100000 to 100000000 | Largest page or PDF fetched, in bytes. A larger one is refused with `source_too_large` and nothing is stored. |
| `max_text_chars` | integer | `2000000` | 10000 to 10000000 | Most characters of text kept from one source; the text of a longer one is cut and marked `truncated`. |
| `page_chars` | integer | `8000` | 1000 to 20000 | Characters per page of `read_source` and of the first page `fetch_source` returns. |
| `fetch_timeout_seconds` | number | `30` | more than 0, at most 120 | Most seconds one fetch may take, redirects included. |

## Job template files

Each `*.json` file in `compute_templates_dir` is one `JobTemplate` ([`compute/backend.py`](../../../src/growbridge/compute/backend.py)). Every file is validated when `serve` starts, and the first bad one stops it with the file name. The rules:

| Field | Rule |
| --- | --- |
| `id`, `version` | A pair must be unique across the files. The newest version of an `id` is the one that runs; a retry of an attempt whose version has been replaced is refused. |
| `script` | A Slurm batch script. It must start with `#!`, must set a time limit (`#SBATCH --time=...` or `-t`) so that a job is bounded, and must not set its own job name (the service adds `gb-<attempt id>`). Parameters arrive only as `DIAGRI_PARAM_<NAME>`, inputs as `DIAGRI_INPUT_<NAME>`; results go to `DIAGRI_OUTPUT_DIR`. |
| `parameters` | A name must be usable in an environment variable name. `kind` is `int`, `float`, `str` or `bool`. A number may have `minimum` and `maximum`, and a float must be finite. A `str` must either list `choices` or declare a `pattern`: a regular expression that the whole value has to match. `max_length` shortens the allowed length; no text is longer than 1000 characters, and a value with a control character is always refused. A `default` must itself pass these rules. A parameter without a `default` is required. |
| `max_cpu_hours`, `max_storage_gb` | Finite numbers, 0 or more. They are what one attempt reserves and, when the API reports no usage, what it is charged. `max_storage_gb` (decimal gigabytes) is also the most that a fetch brings home: the outputs of a job may total at most that many bytes and at most 1000 files, or the fetch is refused before anything is downloaded; a download is watched and cancelled as soon as its file passes what is left of the limit, and what was downloaded is deleted (a little more than the limit can be on disk for a moment, at most what the link carries in 0.25 seconds). Every output must show its size in the FirecREST listing, or the fetch is refused. |
| `result_changing` | Names of parameters; each must exist. Changing one in a retry starts a new analysis version. |
| `max_retries` | Default 2. |

### The Slurm request must fit `max_cpu_hours`

An attempt is charged `max_cpu_hours`, so a template whose job could use more is refused when `serve` starts, and again at a submission ([`compute/slurm_request.py`](../../../src/growbridge/compute/slurm_request.py)). The check multiplies the time limit by the most CPUs the `#SBATCH` lines can ask for:

- Only `#SBATCH` lines before the first command count, with nothing before the `#`; `sbatch` skips the others. The last value of a repeated option wins.
- `sbatch` also reads options from lines that start with `#PBS` or `#BSUB`, even after the first command, and they override the `#SBATCH` lines. A script with such a line anywhere is refused. So is one with a `#SLURM` line before the first command, which `sbatch` reads like `#SBATCH`. Write a comment that begins with one of these words with a space after the `#`.
- The script must set `--time`. Slurm rounds it up to whole minutes.
- The CPUs follow from `--nodes` (the most of a range), `--ntasks`, `--ntasks-per-node`, `--cpus-per-task` and `--gpus`. Without any of them it is 1 CPU. Without `--nodes`, `--gpus` counts as up to one node per GPU. A job with GPUs must set `--cpus-per-task`. `--gpus-per-task` needs `--ntasks`, and is refused next to `--gpus-per-node` or GPUs in `--gres`; use `--ntasks-per-node` there.
- Options whose cost the script does not bound are refused by name: `--array`, `--requeue`, `--exclusive`, `--reboot`, `--core-spec`, `--thread-spec`, `--nodelist`, `--nodefile`, `--spread-job`, `--mincpus`, `--cpus-per-gpu`, `--gpus-per-socket`, `--ntasks-per-gpu`, `--ntasks-per-core`, `--ntasks-per-socket`, `--tres-per-task`, `--hint`, `--extra` (Slurm 22.05 and older read it as `--extra-node-info`), `--extra-node-info`, `--sockets-per-node`, `--cores-per-socket`, `--threads-per-core`, `--distribution=arbitrary`, `--dependency=expand`, node counts in `--constraint` or `--prefer`, and heterogeneous jobs. An option the check does not know, or an abbreviated name, is refused too.
- An option that affects the cost is accepted only in the forms below. Slurm reads more forms, some as more than they seem to say (`--nodes=1-0` has no upper limit), so any other value is refused, and the message names the accepted form.

| Option | Accepted forms |
|---|---|
| `--nodes` | A number, or a range from low to high: `2`, `1-4`. |
| `--ntasks`, `--ntasks-per-node` (or `--tasks-per-node`), `--cpus-per-task` | A number: `4`. |
| `--gpus`, `--gpus-per-node`, `--gpus-per-task` | A number, or one GPU type and a number: `4`, `a100:4`. |
| `--gres`, when it asks for GPUs | `gpu:4` or `gpu:a100:4`, and nothing else in the same value. If the job also needs other resources from `--gres`, ask for the GPUs with `--gpus-per-node`. |
| `--mem`, `--mem-per-cpu`, `--mem-per-gpu` | A number, with `K`, `M`, `G` or `T` after it if needed: `16G`. |
| `--time`, `--time-min` | Minutes, `minutes:seconds`, `hours:minutes:seconds`, `days-hours`, `days-hours:minutes` or `days-hours:minutes:seconds`. Days have at most four digits, the other fields at most five. Not `0`, which means no limit. |

The numbers in the table are whole numbers above 0 with at most nine digits, without a sign, a unit not listed, or a leading zero. Only the fields of a time may be 0 or start with 0. A GPU type starts with a letter and has only letters, digits and `_`.

What only the cluster knows is not checked, so set `max_cpu_hours` with room for it:

- GPU use: `max_cpu_hours` counts CPU hours only, and DiAGRI does not convert GPUs into billing units.
- Whole nodes: a partition can give and bill whole nodes whatever the script asks for. CSC documents this for `medium` and `large` on Roihu; there, ask for all the CPUs of the node. A partition can also have a least number of nodes, and Slurm can raise a smaller job to it.
- Memory: a large memory request can be billed as more CPUs, or make Slurm add CPUs. CPUs can also be rounded up to whole cores.
- Reruns: a cluster can start a job again after a node failure, or after stopping it for a more important job (preemption); `#SBATCH --no-requeue` prevents both.
- Extra time: a cluster can let jobs run past their time limit (`OverTimeLimit` in its Slurm configuration).
- Submit settings on the cluster: `SBATCH_*` environment variables set there override the `#SBATCH` lines, and submit plugins can change what a job asks for.
- Jobs that the script itself submits, and a job that requeues itself (`scontrol requeue`).

## What `load` checks

`load` runs for every command that reads the file. The CLI does not catch these errors, so the command ends with a traceback.

| Order | Check | Error when it fails |
| --- | --- | --- |
| 1 | The file exists at the given or default path (`~` expanded). | `FileNotFoundError` |
| 2 | The file is valid TOML. | `tomllib.TOMLDecodeError` |
| 3 | `data_dir` is present. | `KeyError` |
| 4 | Every field has the type, range and pattern in the tables above, and there is no unknown key. `report_timezone` is a known zone. A role on a model other than the default states both prices. The local device's idle `exhaust` is 0 or at least `exhaust_min_level`. `autonomy_enabled` is on only together with `multi_user`. | `pydantic.ValidationError` |
| 5 | `pump_outlet`, `light_outlet`, `exhaust_outlet` and `fan_outlet` are four different numbers. | `ValueError: Each device must have a separate outlet` |

Template files are not read by `load`; `serve` checks them at start. `load` does not check these: that `data_dir`, `backup_dir` or `compute_templates_dir` exist, that `lan_bind` and `lan_port` are set together, the role names in `roles`, and the tool names in `tools`.

## What `initialize` writes

`growbridge init --device DEVICE` calls `initialize`. It creates the parent directory with mode `0700` and the file with mode `0600`. It never overwrites: if the file exists it fails. It writes these 11 keys and no DiAGRI field.

| Key | Value written |
| --- | --- |
| `device` | the `--device` argument |
| `token` | a new random value from `secrets.token_urlsafe(32)` |
| `data_dir` | `~/.local/share/spiderfarmer-growbridge`, written as an absolute path |
| `controls_enabled` | `false`, or `true` with `--enable-controls` |
| `port` | `8766` |
| `max_pump_seconds` | `5` |
| `pump_cooldown_seconds` | `60` |
| `light_outlet` | `1` |
| `exhaust_outlet` | `2` |
| `fan_outlet` | `3` |
| `pump_outlet` | `4` |

## Values that are never in the file

Credentials are read from the environment of the `growbridge serve` process. All of them matter in DiAGRI mode only. Delivery to real Telegram and SMTP services has not been verified; see [Status and known limitations](Status-and-Known-Limitations.md).

| Variable | Read in | What it is | Rules |
| --- | --- | --- | --- |
| none named in the code | `AnthropicClient` in [`agents/llm.py`](../../../src/growbridge/agents/llm.py) | Model credentials | The client is built as `anthropic.AsyncAnthropic()` with no arguments, so the SDK resolves the credentials from its own environment variables. The tests set `ANTHROPIC_API_KEY`. The SDK is the optional extra `agents`. If the client cannot be built, `serve` logs a warning, raises a `model_client` alert and runs without model roles. |
| `GROWBRIDGE_ROLE_TOKEN_<ROLE>` | `role_tokens_from_env` in [`cli.py`](../../../src/growbridge/cli.py) | Bearer token with which a model role calls the workbench routes. The role id is the suffix in lower case. | At least 32 characters, or `serve` exits before it starts anything. An empty value is ignored. |
| `GROWBRIDGE_TELEGRAM_TOKEN` | `default_channels` in [`runtime.py`](../../../src/growbridge/runtime.py), `TelegramChannel` in [`observer/channels.py`](../../../src/growbridge/observer/channels.py) | Telegram bot token | The `telegram` channel exists only when this and `GROWBRIDGE_TELEGRAM_CHAT_IDS` are both set. |
| `GROWBRIDGE_TELEGRAM_CHAT_IDS` | `default_channels` | Chat ids that receive notifications | Comma-separated. |
| `GROWBRIDGE_EMAIL_TO` | `default_channels` | Recipients of e-mail notifications | Comma-separated. The `email` channel exists only when this and `GROWBRIDGE_SMTP_HOST` are both set. |
| `GROWBRIDGE_SMTP_HOST` | `default_channels`, `_smtp_send` in `observer/channels.py` | SMTP server | The connection always uses STARTTLS. |
| `GROWBRIDGE_SMTP_PORT` | `_smtp_send` | SMTP port | Default `587`. |
| `GROWBRIDGE_SMTP_USER` | `_smtp_send` | SMTP login name | No login when unset. |
| `GROWBRIDGE_SMTP_PASSWORD` | `_smtp_send` | SMTP password | Default empty. |
| `GROWBRIDGE_SMTP_FROM` | `_smtp_send` | `From` address | Default: the SMTP user, or `growbridge@localhost`. |
| `FIRECREST_URL` | `FirecrestBackend` in [`compute/firecrest.py`](../../../src/growbridge/compute/firecrest.py) | Base address of the FirecREST API, e.g. `https://api.roihu.csc.fi/v1` (FirecREST v2). | Part of the all-or-nothing compute setting: with any of the nine names missing (these seven, `compute_templates_dir`, `compute_member`) the compute service does not start and the log names what is missing, never a value. |
| `FIRECREST_TOKEN_URL` | `FirecrestBackend` in [`compute/firecrest.py`](../../../src/growbridge/compute/firecrest.py) | OAuth token endpoint of the robot account, e.g. `https://user-auth.csc.fi/idp/profile/oidc/token`. | Part of the all-or-nothing compute setting: with any of the nine names missing (these seven, `compute_templates_dir`, `compute_member`) the compute service does not start and the log names what is missing, never a value. |
| `FIRECREST_CLIENT_ID` | `FirecrestBackend` in [`compute/firecrest.py`](../../../src/growbridge/compute/firecrest.py) | Client id of the CSC robot account (the account name). | Part of the all-or-nothing compute setting: with any of the nine names missing (these seven, `compute_templates_dir`, `compute_member`) the compute service does not start and the log names what is missing, never a value. |
| `FIRECREST_CLIENT_SECRET` | `FirecrestBackend` in [`compute/firecrest.py`](../../../src/growbridge/compute/firecrest.py) | Client secret of the robot account (its password). Never logged, never in an error, not in `repr`. | Part of the all-or-nothing compute setting: with any of the nine names missing (these seven, `compute_templates_dir`, `compute_member`) the compute service does not start and the log names what is missing, never a value. |
| `FIRECREST_SYSTEM` | `FirecrestBackend` in [`compute/firecrest.py`](../../../src/growbridge/compute/firecrest.py) | The Roihu subsystem: only `cpu` or `gpu`. | Part of the all-or-nothing compute setting: with any of the nine names missing (these seven, `compute_templates_dir`, `compute_member`) the compute service does not start and the log names what is missing, never a value. |
| `FIRECREST_ACCOUNT` | `FirecrestBackend` in [`compute/firecrest.py`](../../../src/growbridge/compute/firecrest.py) | The CSC project the jobs are charged to, e.g. `project_2001234`. Letters, digits and `_` only. | Part of the all-or-nothing compute setting: with any of the nine names missing (these seven, `compute_templates_dir`, `compute_member`) the compute service does not start and the log names what is missing, never a value. |
| `FIRECREST_WORKDIR` | `FirecrestBackend` in [`compute/firecrest.py`](../../../src/growbridge/compute/firecrest.py) | Absolute remote directory under which each job gets its own `gb-<attempt id>` directory, e.g. `/scratch/project_2001234/diagri`. No `..`. | Part of the all-or-nothing compute setting: with any of the nine names missing (these seven, `compute_templates_dir`, `compute_member`) the compute service does not start and the log names what is missing, never a value. |

When neither channel is configured, no notification is queued. Alerts are still recorded and shown by `GET /wb/alerts`, and the runtime raises a `notify_unconfigured` warning alert at start (`build_runtime` and `Runtime.start` in [`runtime.py`](../../../src/growbridge/runtime.py)).

## Frozen-reading thresholds (`SafetyConfig.frozen`)

Not part of the settings file: the thresholds are a field of the approved safety configuration, `SafetyConfig.frozen`, a `FrozenCheck` in [`archive/models.py`](../../../src/growbridge/archive/models.py). A person approves them with the rest of the safety limits (`POST /wb/safety/approve`) and the workbench safety page shows them. The observer flags a sensor whose value stays exactly the same for longer than its threshold.

| Field | Type | Default | Validation | What it does |
| --- | --- | --- | --- | --- |
| `minutes` | dict of sensor name to number | `{"temp": 120, "humi": 60, "co2": 60, "tempSoil": 240}` (`DEFAULT_FROZEN_MINUTES`; every config gets its own copy) | Each value must be greater than 0 and at most 1440 (`0`, negative, NaN, infinity and anything above 1440 are refused). An empty dict is allowed and means no sensor is checked. At approval, a name the device does not have is refused (`approval_invalid`); the AC5 has `temp`, `humi`, `vpd`, `co2`, `ppfd` and `tempSoil`. A misspelt name therefore cannot switch a check off unnoticed. | Minutes a sensor may keep the same value before it counts as frozen. A sensor with no entry is not checked. |
| `max_gap_seconds` | number | `600` | Greater than 0 and at most 3600 (NaN, infinity and larger values are refused). | Longest gap between two readings that still counts as one unbroken run of the same value. |

When no safety configuration has been approved, the thresholds are the defaults above. A safety configuration stored before this field existed has no `frozen` key and loads with the defaults.

## What has no setting

| Feature | State in the code |
| --- | --- |
| External heartbeat (`ExternalMonitor`, `HeartbeatChannel`) | No `Settings` field; it is set by the environment variables `GROWBRIDGE_HEARTBEAT_HOST_URL` and `GROWBRIDGE_HEARTBEAT_RUN_URL`. Both or neither: one alone stops `serve`, neither raises the warning alert `monitor_unconfigured`. The URLs are secrets and are never logged. See [Notifications, daily reports and backup](Notifications-Reports-and-Backup.md). |
| Compute service (`ComputeService`) | Set by `compute_templates_dir`, `compute_member` and the seven `FIRECREST_*` environment variables, all or none. All set: `serve` builds the compute service over `FirecrestBackend`. None set: no compute service. Some set: no compute service and a warning in the log that names what is missing. A bad template, a missing `pyfirecrest` or an invalid `FIRECREST_SYSTEM`, `FIRECREST_ACCOUNT` or `FIRECREST_WORKDIR` stops `serve`. Not verified against the real CSC service; see [Status and known limitations](Status-and-Known-Limitations.md). |
| Alert rules | No `Settings` field. `DEFAULT_ALERT_RULES` in `runtime.py` is empty. |
| Operator accounts | Stored in `data_dir` by `growbridge operator add`, not in the file. |

## Multi-user

With `multi_user = true` (and `auto_research = true`) every operator has a role, `user` or `admin` (`growbridge operator add --admin` makes the first administrator). An operator locks greenhouses on the console's Greenhouses page; a project belongs to the operator who created it; acting on a stage needs both the project and the lock of the stage's greenhouse. Operators see only their own projects, stages, alerts and receipts; administrators see everything, pause or stop any stage in an emergency, manage accounts, force a release and hand an abandoned project to someone else. Users bring their own plants and take them away: the holder releases a greenhouse only after confirming the plants are gone. A release hands the care rules back; from then on the greenhouse has no current stage, so readings belong to no experiment and no daily report is written for the old project. Before a greenhouse's first stage and after a release (including after someone locks it and before their stage starts; not after a round is aborted or delivered without a release, since the plants may still be inside), the executor holds its device at the greenhouse's `idle` levels, if any: protection rules keep priority, the pump is never written, and the levels come back after a lost link or a restart. A change made by hand on the controller stays until the next restart. Design: [`docs/superpowers/specs/2026-11-16-multi-user-locks-design.md`](../../superpowers/specs/2026-11-16-multi-user-locks-design.md), [`docs/superpowers/specs/2026-11-24-empty-chamber-handover-design.md`](../../superpowers/specs/2026-11-24-empty-chamber-handover-design.md).

**Switching it on for an existing installation.** Create the first administrator with `growbridge operator add --admin <name>`. Every project made before has no owner: only administrators see it, and nobody can act on it until an administrator hands it over (Administration page, or `POST /wb/admin/projects/{project_id}/owner`), which needs the project to have no unfinished stage. Alerts open at the upgrade have no owner either: they show to administrators only, and some come back once with an owner, so expect one round of duplicate notifications.

```toml
multi_user = true

[[greenhouses]]
id = "gh-01"
name = "Greenhouse 1"
device_id = "SF-GGS-PS5"
idle = { light = 0, exhaust = 25, fan = 0 }
```

## Examples

Minimal bridge-only configuration. Controls stay off.

```toml
device = "YOUR_SCANNED_ADDRESS"
token = "REPLACE_WITH_AT_LEAST_24_CHARACTERS"
data_dir = "/absolute/path/to/data"
```

Minimal DiAGRI configuration with both entries, backups and the model roles on their defaults.

```toml
device = "YOUR_SCANNED_ADDRESS"
token = "REPLACE_WITH_AT_LEAST_24_CHARACTERS"
data_dir = "/absolute/path/to/data"
controls_enabled = true
auto_research = true
lan_hosts = ["YOUR_PI_LAN_ADDRESS"]
lan_bind = "YOUR_PI_LAN_ADDRESS"
lan_port = 8767
overlay_hosts = ["YOUR_PI_OVERLAY_NAME"]
backup_dir = "/absolute/path/to/backup"

[roles.orchestrator]

[roles.planner]

[roles.researcher]

[roles.literature]
```

## See also

- [CLI reference](CLI-Reference.md)
- [HTTP, workbench and MCP interfaces](API-Reference.md)
- [Enable DiAGRI](Enable-DiAGRI.md)
- [Notifications, daily reports and backup](Notifications-Reports-and-Backup.md)
- [Glossary](Glossary.md)
