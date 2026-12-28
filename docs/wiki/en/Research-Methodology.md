# Research methodology

[简体中文](../zh-CN/Research-Methodology.md)

This page is for a plant scientist who wants to know how DiAGRI designs and analyses an experiment in one tent, and how far its conclusions can be trusted. No programming is needed to follow it. The links to code are there so that every rule can be checked.

Read this first: the methods below have been tested on the simulated AC5 and on synthetic numbers only. No real experiment has been run with them, and some steps have no command or button yet (see the last section and [Status and known limitations](Status-and-Known-Limitations.md)). The design background is in sections 4.8, 6.3, 6.5 and 9 of the [architecture document](../../diagri-agent-architecture.zh-CN.md).

## The tent is the experimental unit

The AC5 sets light, exhaust and fan for the whole tent. Every plant in the tent gets the same treatment at the same time. The plants are therefore repeated observations of one unit, not independent replicates. Ten plants under 70 % light tell you about that tent in those weeks. They do not tell you what 70 % light does in general.

DiAGRI builds this into the arithmetic. Before any comparison, `unit_table` in [`research/stats.py`](../../../src/growbridge/research/stats.py) averages all plants and all measurement days of one tent in one round into a single value. Six plants measured on five days give the same unit value, and the same number of replicates, as one plant measured once ([test](../../../tests/research/test_research_stats.py)).

What this means for replication: an independent replicate of a treatment is a round in which it ran, whatever the number of tents. Tents of the same round share its batch, season and handling, so a second tent of a treatment makes that round's value more precise but is not a second replicate. One round with four tents for two treatments has one replicate of each. Replication therefore always costs time, with one tent or with several.

## A single-tent series with blocks

With one tent, treatments have to follow each other in time. A plan of "control first, then treatment" cannot separate the treatment from the season, the seed batch or an ageing lamp. The remedy is a series of rounds grouped into blocks. A block is a set of neighbouring rounds in which every treatment appears once. Treatments are compared inside a block, where conditions are most alike.

The example protocol `make_protocol` in [`sim/fixtures.py`](../../../src/growbridge/sim/fixtures.py) asks whether canopy area grows faster under 70 % light than under 40 % light, the control. It has four rounds in two blocks:

| Round | Block | Tent | Treatment |
| --- | --- | --- | --- |
| 1 | 1 | `tent-1` | `high` (light 70 %) |
| 2 | 1 | `tent-1` | `control` (light 40 %) |
| 3 | 2 | `tent-1` | `control` (light 40 %) |
| 4 | 2 | `tent-1` | `high` (light 70 %) |

The primary endpoint is `canopy_area_growth` and the planned analysis is `paired_block`. An operator starts each round; see [Run a research round](Run-a-Research-Round.md).

## Randomization that can be reproduced

The order of the treatments inside a block is random, so that nobody can give the better weeks to one treatment, even without meaning to. `randomize_series` in [`planning/design.py`](../../../src/growbridge/planning/design.py) shuffles the treatments once per block, using a random generator started from the seed in the protocol (`randomization_seed`). The same seed always gives the same order. The seed `20261118` gives exactly the table above.

Because the seed is recorded, anyone can repeat the draw. `check_experimental_design` does so, and reports `seed_mismatch` when the recorded allocation is not what the seed gives. This finding is advisory. It does not block the design, but it tells a reviewer that the order did not come from the recorded randomization.

For several tents, `randomize_tents` shuffles the treatments over the tents in every round, and the round is the block.

## Design checks

`check_experimental_design` reads a protocol and returns findings. All except the last block the design.

| Finding | Meaning | Example |
| --- | --- | --- |
| `unknown_treatment` | An allocation names a treatment the protocol does not define. | |
| `missing_control` | The control is not one of the treatments, or is never allocated. | |
| `no_replication` | A treatment runs in fewer than two rounds. Several tents in one round count as one. | One round of each treatment, or one round with four tents for two treatments. |
| `unbalanced_block` | Inside a block the treatments do not appear equally often. | A block with two `high` rounds and no `control`. |
| `confounded_with_time` | In a one-tent series, each treatment occupies one unbroken stretch of rounds. | `control`, `control`, `high`, `high`. |
| `seed_mismatch` | The allocation does not follow from the recorded seed. Advisory. | |

The example protocol passes with no findings. The planner runs this check with its `check_experimental_design` tool. The check judges a protocol before it is used: it never stops an experiment whose protocol is already saved. Such an experiment runs on and can be reported, and its report gets the label its replicates allow ([Honest downgrade](#honest-downgrade)).

## How many blocks: the sample-size estimate

`estimate_sample_size` returns a number of blocks. You give it the effect you want to detect and a standard deviation `sd`. The significance level `alpha` is 0.05 and the power is 0.8 unless you change them.

The report compares the treatments inside each block, for both methods, so the count needs the standard deviation of that difference, `sd_diff`:

- For `paired_block`, `sd` is already the standard deviation of the differences within blocks: `sd_diff = sd`.
- For `two_group`, `sd` is that of single values under the same treatment, from round to round: `sd_diff = √2 × sd`, the value for two independent values. When the rounds of one block vary together the true value is smaller, so this is the cautious choice.

The starting point is the normal approximation with a small-sample correction, rounded up:

```text
f = ((z(1 - alpha/2) + z(power)) × sd_diff / effect)² + z(1 - alpha/2)² / 2
```

`f` is never below `n₀`, the smallest number of blocks at which the test described below can reach `alpha` at all: 6 blocks for 0.05, 8 blocks for 0.01 (and never below 2, `MIN_SAMPLE_SIZE`). Close to `n₀` the approximation promises too much, because the test is stricter there: 6 blocks conclude only when all 6 differences have the same sign. So three rules follow, where Φ is the standard normal distribution function:

1. If `Φ(effect / sd_diff)^n₀`, the probability that all `n₀` differences point the right way, reaches the power, the result is `f`.
2. Otherwise, if `f` is at most `2 × n₀`, the result is `f + 1`.
3. Otherwise the approximation is good enough, and the result is `f`.

In simulations at `alpha` 0.05 the power is then at most 0.01 below the one asked for. At some stricter levels, such as 0.01, it can be up to 0.03 below when the result is `n₀ + 1`.

The power holds only when the `sd` you enter is right, the differences are roughly normal, the blocks are independent, and every planned block is completed. If the `sd` is too small, the true power is lower.

| `paired_block`, `sd` 1.0, effect | Blocks | `two_group`, `sd` 1.0, effect | Blocks |
| --- | --- | --- | --- |
| 1.9 | 6 | 2 | 7 |
| 1.7 | 7 | 1.5 | 10 |
| 1 | 11 | 1 | 18 |
| 0.5 | 34 | 0.5 | 65 |

An effect of 100 with `sd` 0.1 still needs 6 blocks, with either method: fewer can never conclude.

For a series, the `sd` must describe how much rounds differ from each other. Variation between plants inside one tent is not that number; section 6.3 of the architecture document says a one-tent pilot cannot supply it.

### Tents side by side: counting rounds

When the treatments run side by side in tents, every round is one block, and the same function counts the rounds: the same numbers give the same count as in a series. In the guided setup the layout decides only the limit, 100 blocks in a series and 200 rounds side by side, in the draft and in the scale editor. The `sd` is always for **one tent per treatment**, from round to round:

| Method | `sd` is the standard deviation of | `sd_diff` |
| --- | --- | --- |
| `paired_block` | the difference between one tent of each of two treatments in the same round | `sd` |
| `two_group` | the value of one tent under the same treatment | `√2 × sd` |

- **The result is not divided by the number of tents per treatment.** Tents of one treatment in the same round share that round's batch, season and handling, and the report averages them into one value. The evidence is the number of rounds. More tents per treatment add power, but they never replace a round. Dividing would be right only if the treatment effect were exactly the same in every round, which no data can promise beforehand.
- **`two_group` is counted as pairs**, because the report compares the treatments within each round. The difference of two independent values has a standard deviation of `√2 × sd`; when tents in the same round vary together the true value is smaller, so this is the cautious choice. The floor of 6 rounds (for `alpha` 0.05) applies here too: with 4 rounds the smallest possible p-value is 0.125.
- **6 rounds are given only when they are likely enough to conclude**, that is, when the probability that all 6 rounds point the same way reaches the power. For the usual 0.8 the effect must be at least about 1.8 times the standard deviation of the difference. For a smaller effect the count is at least 7 rounds. The power assumes that the `sd` you enter is right.
- **More than two treatments** do not change the count. Each treatment is compared with the control on its own, and there is no correction for multiple comparisons, in the count or in the report.

Examples: an effect of 0.5 with `sd` 1.0 needs 34 rounds for `paired_block` and 65 for `two_group`, with any number of tents per treatment. An effect of 2 with `sd` 1.0 needs 7 rounds for `two_group`.

## The estimate and the test, worked by hand

Suppose the four rounds are finished and three plants were measured in each. The numbers are invented for this page.

| Round | Block | Treatment | Plant values | Unit value (mean) |
| --- | --- | --- | --- | --- |
| 1 | 1 | `high` | 2.1, 1.9, 2.0 | 2.0 |
| 2 | 1 | `control` | 1.0, 1.1, 0.9 | 1.0 |
| 3 | 2 | `control` | 1.3, 1.2, 1.1 | 1.2 |
| 4 | 2 | `high` | 2.0, 1.8, 1.9 | 1.9 |

**The estimate.** In each block, `paired_block_estimate` takes treatment minus control: 2.0 − 1.0 = 1.0 in block 1, and 1.9 − 1.2 = 0.7 in block 2. The effect is the mean of the block differences: (1.0 + 0.7) / 2 = 0.85.

**The test.** If light made no difference, it would not matter which round of a block was called `high`, and each block difference could just as well have had the opposite sign. The exact sign-flip permutation test lists every combination of signs and counts how often the sum is at least as far from zero as the observed sum, 1.7.

| Block 1 | Block 2 | Sum | As far from zero as 1.7? |
| --- | --- | --- | --- |
| +1.0 | +0.7 | +1.7 | Yes. This is what was observed. |
| +1.0 | −0.7 | +0.3 | No |
| −1.0 | +0.7 | −0.3 | No |
| −1.0 | −0.7 | −1.7 | Yes |

Two of the four patterns count, so p = 2 / 4 = 0.5. Running `unit_table`, `paired_block_estimate` and `conclusion` on these values gives the same: effect 0.85, 2 blocks, p = 0.5, conclusion `uncertain`.

## Why two blocks are not enough

The observed pattern and its mirror image always count. With n blocks there are 2ⁿ patterns, so the smallest p-value the test can ever give is 2 / 2ⁿ, however large the effect is.

| Blocks | Sign patterns | Smallest possible p |
| --- | --- | --- |
| 2 | 4 | 0.5 |
| 3 | 8 | 0.25 |
| 4 | 16 | 0.125 |
| 5 | 32 | 0.0625 |
| 6 | 64 | 0.03125 |

Two blocks can never give a p-value below 0.5, and five blocks still cannot get below 0.05. Six is the first number that can. For two treatments in one tent, six blocks are twelve rounds.

The floors in the code:

- **Fewer than 2 complete blocks** (`MIN_BLOCKS`): no effect is estimated, and the report says so. A block is complete when it has both the control and the treatment.
- **Fewer than 6 blocks** at the level 0.05: an effect and a p-value are reported, but the conclusion is `uncertain`.
- **More than 20 blocks**: the test is no longer exact. It draws 20,000 sign patterns with a fixed seed, counts the observed pattern as one of them so that p is never 0, and notes that the p-value is approximate.

## The confirmatory gate

A confirmatory analysis is one whose method was fixed before the data were seen. A result may be called confirmatory only if all of the following hold. The code is `ConfirmatoryRunner` in [`research/analysis.py`](../../../src/growbridge/research/analysis.py).

1. **The script is frozen by its hash, before any stage has started.** The operator freezes it with `POST /wb/protocols/PROTOCOL_ID/analysis`, which calls `freeze_analysis`. It records the SHA-256, the text of the script and who froze it, for one version of the protocol. A version has one script. A script that differs from the recorded hash, or from the hash written in the protocol, is refused (`script_hash`). The script is compiled when it is frozen, never run, and a script that does not compile is refused (`param`): a frozen script cannot be corrected, so a typo must not burn the only attempt. Freezing is refused (`state`) once any stage of a round that runs the protocol version has started, because the analysis must be fixed before the outcome data can be seen (section 6.5 of the architecture document).
2. **The data are a frozen, complete and verified snapshot.** Before the run, the manifest and every file of the data snapshot are hashed again and compared, and the snapshot must be complete (coverage of at least 0.9). Otherwise the run is refused (`snapshot_incomplete`). See [Data, archive and traceability](Data-Archive-and-Traceability.md).
3. **One run.** The operator starts it with `POST /wb/analysis/runs`, which runs the stored script. A protocol version can run its script on a given snapshot once. A second attempt is refused (`already_run`). A run that fails or exceeds 600 seconds still uses up the attempt, and it is recorded as exploratory.
4. **All of the data was collected after the freeze.** Every stage behind the snapshot started at or after the freeze, and every manual measurement in it was recorded at or after it (the archive's own recording time counts, not the `measured_at` an operator types in). Otherwise the run is refused (`state`). Freezing is refused too when a snapshot or a measurement already exists for an experiment that the protocol version's rounds use. Data collected before the freeze can never be confirmatory: reusing an old experiment in a round of a new protocol version does not make it new, and an experiment shared by rounds of more than one version cannot be run at all.
5. **Filter by variable ID.** The script reads `measurements.jsonl` in the snapshot directly, so it should select rows by the standard variable ID (the `metric` field), never by a free-text name. The snapshot's `catalog.json` records which catalog version and variables the data use. See [Variable catalog](Variable-Catalog.md).
6. **The script runs in a sandbox**, with no network and a read-only view of the snapshot ([`research/sandbox.py`](../../../src/growbridge/research/sandbox.py)). The sandbox exists on macOS (`sandbox-exec`) and on Linux with bubblewrap installed. On any other system, or where bubblewrap is missing or fails its self-test, it refuses to run anything (`sandbox_unavailable`). On macOS the startup check runs a small probe script under `sandbox-exec`; if Python does not start there, analysis is refused in the same way until the operator fixes the cause named in the server log and restarts DiAGRI ([Denial codes and events](Denial-Codes-and-Events.md)).

A report is analysed under the protocol version its data was collected under, read from the rounds of the snapshots it cites, never from the latest saved version; snapshots of more than one version are refused (`param`). The round of each experiment, which decides the treatment its measurements count for, also comes from the server: its place among the project's rounds of that protocol, across all versions and including aborted rounds. The researcher states a round for each snapshot, and one that differs is refused (`param`). So is an experiment with stages in several rounds, and a round for which the protocol version allocates no treatment, because the server cannot tell which treatment such data belongs to. When a report is published, the server checks that such a run succeeded for every snapshot the report uses. If not, the label is at most exploratory. While a script is frozen for the protocol version, publishing is refused (`state`) until the run of every snapshot the report cites has ended, so that a round is not delivered with an exploratory conclusion before the operator has run the analysis. A run that ended in failure lets the report through, as exploratory. The whole path, from the freeze to a confirmatory report, is exercised by [`test_e2e_confirmatory.py`](../../../tests/e2e/test_e2e_confirmatory.py) with a fake sandbox.

## Honest downgrade

The label of a report is computed by the server from the protocol and the frozen data. The researcher cannot set it. `classify` applies five rules:

| Rule | Threshold in the code | Label | Where the fact comes from |
| --- | --- | --- | --- |
| Too few independent replicates | Fewer than 2 replicates (`MIN_REPLICATES`). Only blocks with a value of the primary endpoint for both the control and the treatment count, and in them a round counts for a side only if that side has a value of its own from it. A failed round and its make-up round are one replicate, and so are several tents or blocks in one round. | descriptive | The complete blocks of the analysis, and the rounds with data behind them |
| Treatment cannot be told from time | `confounded_with_time` | descriptive | The design check, applied to the rounds that have data |
| Too much is missing | Above `max_missing_fraction` in the protocol, 0.2 by default | exploratory | The larger of two numbers: the share of planned units with no measurement of the primary endpoint, and 1 minus the lowest snapshot coverage. Only the protocol rounds that ran count: a round the report cites or one with a started stage. A round nobody has run yet is not missing data (too few rounds lowers the label through the replicate rule instead); a round that ran and is left out of the report still counts. |
| The plan changed after outcomes were seen | The flag `changed_after_outcomes` | exploratory | Declared by the researcher; the server cannot see it |
| The treatment deviated from the approved plan | Above `max_deviation_fraction`, 0.1 by default | exploratory | The larger of two numbers: the share of experiments with a recorded intervention, whose recorded device levels never show the round's allocated treatment (a catalog factor applied through a channel counts like a channel level), whose recorded hours a day on some complete local day are more than 15 minutes (`DELIVERED_TOLERANCE_MINUTES`) from the factor's hours, or with more than 10 % of their planned manual tasks not done in time; and the fraction the researcher declares |

Descriptive outranks exploratory, and every reason is written into the report. Three more caps lower a confirmatory label to exploratory on the way out ([`agents/handlers_report.py`](../../../src/growbridge/agents/handlers_report.py), [`research/report.py`](../../../src/growbridge/research/report.py)): no successful confirmatory run for every snapshot, an incomplete snapshot, and a holdout that was already read once.

**Device-applied factors.** A catalog factor can name the device channel that applies it and how: a level, or hours a day (a photoperiod is the light, in hours a day). The report counts the hours from the samples, by local day in the stage's timezone, and only for days whose whole length is known: a gap of more than 15 minutes (`MAX_SAMPLE_GAP_SECONDS`) between samples, or an unreadable level, leaves the day out. A day on which the clocks change is 23 or 25 hours long and counts its real hours: a 20:00 to 08:00 schedule followed exactly records 11 h on the day the clocks go forward, so that day is a deviation, and the note names it as a clock-change day. A factor on a channel the device does not report back is listed as not verified, never as delivered. A new protocol cannot give such a factor a value that is not a number. Under a protocol saved before that rule, filing the run sheet gives a `treatment_not_applied` finding that does not block, so a running stage can go on, and the report counts the round as a deviation when the samples record that channel, because no recorded level or hours can match a text; without readings the round is listed as not verified. A level must also be a whole number, the only levels the device takes. A level such as 70.5 in a protocol saved before that rule is compared as 70.5, never as 70: a sheet that sets 70 gets the same finding that does not block, a sheet that sets any other level is blocked, and the report counts the round as a deviation when the samples record that channel.

**Manual tasks.** The snapshot holds the manual task occurrences the run sheet planned in the stage window and the records the operator made on the stage page ([`planning/manual_tasks.py`](../../../src/growbridge/planning/manual_tasks.py)). An occurrence counts as done in time when its latest record says done, at most two hours after it was due (`ON_TIME_SECONDS`), or before the stage ended for a task with `make_up_allowed`, and the record was entered at most a day after that deadline (`LATE_ENTRY_SECONDS`), so a done time stated long afterwards cannot make it count. Late, skipped and unrecorded occurrences all count as not done. Each snapshot is judged at the time it was frozen, with the records present then (`manual_tasks_judged_at` in its manifest): an occurrence not yet due, or still within its time, is left out, so a snapshot frozen at the stage end or mid-stage shows no deviation that has not happened. Those occurrences were not checked, though: the report notes them per round (`manual_tasks_unsettled`) and caps the label at exploratory (`manual_tasks_unchecked`); freeze again after the last deadline for a full check. A round with any of those gets a limitation note; one with more than 10 % (`MAX_MISSED_SHARE`) counts as deviated. A snapshot frozen before manual tasks were frozen with it is left out of this check.

**Missing action records.** When the archive still lacked device action records of a round as its data was frozen, the report says how many in a limitation (`actions_not_archived`). When the archive could not be read, so that not all records could be compared, a limitation says that more may be missing (`actions_not_fully_compared`). The label does not change, because whether a treatment ran is checked against the samples.

**The language of the notes.** Each reason and limitation the server adds is a coded note ([`research/notes.py`](../../../src/growbridge/research/notes.py)) with an English and a Chinese text. The report stores them under `notes`, each with `code`, `kind` (`reason` or `limitation`), `params` and `text` (`en`, `zh`), next to the model's own `model_limitations`. The round page shows them in the console's language. The plain-text fields `reasons`, `limitations` and `conclusion_text` keep the Chinese text, so older readers of the file see what they always saw.

The researcher can pass three flags: `changed_after_outcomes`, `early_terminated` and `deviation_fraction`. Each can only make the result stricter. A report that would be confirmatory but has unresolved questions, or lost the label because of an incomplete snapshot, goes to review (`needs_review`) and the round is not delivered.

## "Uncertain", never "no effect"

A small experiment that finds no difference has not shown that there is none. `conclusion` therefore has three outcomes: `supported` (支持), `not_supported` (未获支持) and `uncertain` (不确定). There is no outcome called "no effect".

The conclusion is `uncertain` when any of these is true:

- the experiment was stopped early (the flag `early_terminated`);
- fewer complete blocks were achieved than the protocol planned;
- no effect could be estimated (fewer than 2 complete blocks);
- there are too few blocks for the test to reach 0.05 (fewer than 6).

Only otherwise does the p-value decide: `supported` below 0.05, `not_supported` from 0.05 upwards.

The code does not compute a confidence interval. It does not judge how wide an interval is; it applies the four rules above. The example protocol, with its two blocks, always ends as `uncertain`. It has the size of a pilot.

## Holdout data for prediction models

A prediction model must be judged on data it has never touched. `HoldoutRegistry` in [`research/holdout.py`](../../../src/growbridge/research/holdout.py) keeps the books:

- **Names are resolved through the [variable catalog](Variable-Catalog.md).** A name the catalog cannot resolve counts as a held-out outcome: it is hidden in held-out batches and for measurements without a batch. Registration requires every outcome field to resolve, and is refused (`state`) if any existing measurement in the held batches has an unresolvable name; the error lists them. A holdout registered before that rule whose outcome fields include a name the catalog cannot resolve cannot tell its outcomes apart, so every measurement of its held batches (and every measurement without a batch) is hidden.
- A holdout is registered by batch with `POST /wb/holdouts`, which names the held-out batches, the development batches and the outcome fields. It needs at least 2 development batches (`MIN_DEVELOPMENT_BATCHES`), no batch on both sides, and no empty or repeated name. The registration keeps the development batches and who registered it.
- **Registration must come before the outcome data.** If any experiment of the project already has a manual measurement of a held-out batch with an outcome metric, registering is refused (`state`): that data may already have been seen. A measurement with no batch counts, a corrected measurement still counts, and so does one in an experiment that no stage owns (it cannot be shown to belong to another project; the measurement route no longer accepts such a measurement). The check runs as one query over the stored measurements. The same idea as freezing an analysis script before the data.
- From then on, outcome measurements of the held-out batches are left out when a dataset is frozen. An outcome with no batch is treated as held out. The snapshot manifest records how many were left out.
- Before an evaluation, the model, its features and its preprocessing are registered by hash. An unregistered model is refused (`model_unregistered`).
- The first evaluation on a holdout may be confirmatory. Every later one is exploratory. Every read is logged with its time and reader.
- `late_features` lists features that were received only after the time of the prediction.
- **There is no process yet that scores a model on the holdout.** `register_model` and `evaluate` are a label gate only: they check hashes and count reads. Nothing computes a prediction score without showing the held-out outcomes to the model, which needs its own design. Registering a model has no route.

## What the researcher can reach

The researcher is a language model, so its tools are fenced in ([`agents/handlers_common.py`](../../../src/growbridge/agents/handlers_common.py), [`agents/handlers_researcher.py`](../../../src/growbridge/agents/handlers_researcher.py)):

- **Scoped to the task's project.** `inspect_stage_data`, `freeze_dataset`, `run_local_analysis` and `publish_research_report` each name a research task, and the name must be the task the dispatcher is running: the server binds the task for the run, and an id from the model is only compared with it, never trusted. A task of another role or project, a second task of the same project, and a call outside a dispatched run are all refused. A stage, a round or a snapshot can be used only if it belongs to the same project as that task. Anything else is refused with `scope`, and a snapshot of another project looks the same as one that does not exist.
- **One owner per experiment.** A snapshot's project is the project of the stage that runs its experiment. The workflow refuses a run sheet that reuses another project's `experiment_id`, and an experiment claimed by stages of two projects has no owner, so every scope check on it refuses.
- **One round per experiment.** The stages of one round may share an `experiment_id`, a redo of a stopped stage included. A run sheet that adds a stage to another round of the project under that id is refused (`state`, reason `experiment_of_another_round`), also when the first round was aborted: its data exists and it keeps its round number. The new round needs a new experiment id. Stages stored before this check keep their experiment and can still be run, stopped and finished, but reports refuse their data.
- **No holdout rows.** A snapshot whose measurement file contains outcomes of a held-out batch is refused before anything is read or mounted. This catches snapshots that were frozen before the holdout was registered.
- **Limits from the run sheet.** When data are frozen, the time window and the sampling limits come from the run sheet, not from the model.
- **Own analyses are exploratory.** Anything the researcher runs with `run_local_analysis` is labelled exploratory.

## What is not there yet

- No model tool and no CLI command freezes or runs the analysis script; the operator does both through the workbench. `register_model` has no route or tool: only tests call it.
- `randomize_series`, `randomize_tents` and the make-up rule for a failed round (`make_up_allocation`) are functions without a tool. The design check only compares an allocation with its seed.
- The effect and the p-value in a report are computed by the server with `paired_block_estimate`. The output of the frozen script stays in the run folder and is not copied into the report.
- One confirmatory run covers one snapshot. Section 6.5 of the architecture document describes a single run over all rounds of a series; the code has no such run.
- No confidence interval and no detectable-difference calculation exist.

## See also

- [Data, archive and traceability](Data-Archive-and-Traceability.md)
- [Design decisions](Design-Decisions.md)
- [The agents](The-Five-Agents.md)
- [Run a research round](Run-a-Research-Round.md)
- [Denial codes and stage events](Denial-Codes-and-Events.md)
- [Glossary](Glossary.md)
