# Changelog

What changed in DiAGRI, for the people who use it and run it.

- **Versions are deploys.** DiAGRI has no version numbers. Each dated section is one deploy to the greenhouse: everything listed there runs there from that day. **Unreleased** lists what has reached `main` but is not in the greenhouse yet.
- **Groups.** Each section lists its changes as **Added** (something new you can use), **Changed** (something that works differently now) and **Fixed** (something that did not work as it should), each with the pull request that made it.
- **What is left out.** Changes to the tests only, to CI and to the development team's own tooling are summed up in one line per section or left out. Documentation fixes are summed up in one line.
- **How it is kept.** A pull request that changes behaviour does not edit this file. It adds one small file to [`changelog.d/`](changelog.d/README.md), and each deploy folds those files into its dated section. This keeps pull requests that are open at the same time from conflicting here.

## Unreleased

Merged after the 2026-12-08 deploy, not yet running in the greenhouse. Pull requests merged after #99 keep their entries in [`changelog.d/`](changelog.d/) until the next deploy folds them in here.

### Added

- A literature agent finds and archives sources, and keeps their text away from the model roles that can act. ([#58](https://github.com/kirinhcl/diagri/pull/58))
- A task shows what it is waiting for, and a literature task that is stuck can be handed to a person. ([#60](https://github.com/kirinhcl/diagri/pull/60))
- Once a model run's time limit has passed, the rest of its turn is refused. ([#61](https://github.com/kirinhcl/diagri/pull/61))
- An alert when the grow light is on but the PPFD reading stays dark. ([#64](https://github.com/kirinhcl/diagri/pull/64))
- A recovery held because the pump-off was not confirmed now resumes by itself when the device read-back and the edge show the pump is off. ([#71](https://github.com/kirinhcl/diagri/pull/71))
- Analysis scripts run with limits on CPU time, file size and open files, and a stopped run says which limit stopped it. Holdout, compute and role-token reads are limited to their project. ([#72](https://github.com/kirinhcl/diagri/pull/72))
- A design rulebook page in the console. Run-sheet findings name the design rules behind them, and each protocol version, run sheet and approval records the design check it passed. ([#86](https://github.com/kirinhcl/diagri/pull/86))

### Changed

- The exhaust slider on the device panel respects the controller's minimum level. ([#63](https://github.com/kirinhcl/diagri/pull/63))
- The copyright holder is named as the DiAGRI contributors. ([#68](https://github.com/kirinhcl/diagri/pull/68))
- Renewing a stage's approval is recorded as an intervention, and counts findings the same way as the review of a running stage. ([#74](https://github.com/kirinhcl/diagri/pull/74))
- One sign-in now counts as re-authentication for the whole session. ([#75](https://github.com/kirinhcl/diagri/pull/75))
- Planned irrigation is offered only on the on-site entry of the workbench. ([#82](https://github.com/kirinhcl/diagri/pull/82))

### Fixed

- The demo helper's measurements pass the workbench's own check, and the demo recorder sets the study up through the guided setup. ([#37](https://github.com/kirinhcl/diagri/pull/37))
- Trace replay compares the prompt the dispatcher would really send. ([#59](https://github.com/kirinhcl/diagri/pull/59))
- Slow remote device I/O no longer holds up the runtime tick, and sign-in keys are derived off the event loop. ([#65](https://github.com/kirinhcl/diagri/pull/65))
- A pump hold records how long it actually lasted. ([#66](https://github.com/kirinhcl/diagri/pull/66))
- The runtime is stopped before the server exits on SIGTERM or SIGINT. ([#67](https://github.com/kirinhcl/diagri/pull/67))
- The pump-off shutdown step still runs when a second Ctrl-C forces the server to exit. ([#69](https://github.com/kirinhcl/diagri/pull/69))
- An exhaust slider level queued below the minimum is dropped when the operator lets go. ([#70](https://github.com/kirinhcl/diagri/pull/70))
- Approving a safety configuration checks each protection rule's sensor and unit. ([#76](https://github.com/kirinhcl/diagri/pull/76))
- Protection writes are re-sent only a bounded number of times when the read-back fails. ([#79](https://github.com/kirinhcl/diagri/pull/79))
- Care and idle writes are held back on a channel whose last write has an unknown result. ([#85](https://github.com/kirinhcl/diagri/pull/85))
- Stopping the server waits only a bounded time for the background jobs and the backup job to close. ([#93](https://github.com/kirinhcl/diagri/pull/93), [#96](https://github.com/kirinhcl/diagri/pull/96))
- When the shutdown step fails, the server keeps the signal's exit status and warns that the pump may still be on. ([#94](https://github.com/kirinhcl/diagri/pull/94), [#97](https://github.com/kirinhcl/diagri/pull/97))
- The console has text for an unsettled `write_refused` alert. ([#98](https://github.com/kirinhcl/diagri/pull/98))
- Documentation: the re-authentication and protection re-send wording, the code structure page and one Chinese term for an unknown write result now match the code, and old plans no longer hold absolute local paths. ([#78](https://github.com/kirinhcl/diagri/pull/78), [#81](https://github.com/kirinhcl/diagri/pull/81), [#84](https://github.com/kirinhcl/diagri/pull/84), [#87](https://github.com/kirinhcl/diagri/pull/87), [#89](https://github.com/kirinhcl/diagri/pull/89), [#95](https://github.com/kirinhcl/diagri/pull/95))

Not listed one by one: tests, and the development team's own tooling and process ([#62](https://github.com/kirinhcl/diagri/pull/62), [#73](https://github.com/kirinhcl/diagri/pull/73), [#77](https://github.com/kirinhcl/diagri/pull/77), [#80](https://github.com/kirinhcl/diagri/pull/80), [#83](https://github.com/kirinhcl/diagri/pull/83), [#88](https://github.com/kirinhcl/diagri/pull/88), [#90](https://github.com/kirinhcl/diagri/pull/90), [#91](https://github.com/kirinhcl/diagri/pull/91), [#92](https://github.com/kirinhcl/diagri/pull/92), [#99](https://github.com/kirinhcl/diagri/pull/99)).

## 2026-12-08

The greenhouse runs `main` at commit `aa6f765`. Deploys before this one were not tracked, so this section holds everything merged up to that commit.

### Added

- A pump watchdog and the detection of frozen readings. ([#2](https://github.com/kirinhcl/diagri/pull/2))
- Model roles (orchestrator, planner, researcher) run a whole research round, with a conversation per project, the live environment page, treatment checks and manual tasks. ([#4](https://github.com/kirinhcl/diagri/pull/4))
- A stage auditor agent, with rule checks beside it. ([#6](https://github.com/kirinhcl/diagri/pull/6))
- Scripts that record a narrated demo of a full research round. ([#11](https://github.com/kirinhcl/diagri/pull/11))
- Every refusal says why, with a registered reason. ([#12](https://github.com/kirinhcl/diagri/pull/12))
- Several user accounts, administrators, project owners and greenhouse locks. ([#14](https://github.com/kirinhcl/diagri/pull/14))
- The variable catalog, a controlled vocabulary of the variables a study measures. ([#17](https://github.com/kirinhcl/diagri/pull/17))
- Round memory: model tasks start from the project's earlier rounds, reports and decisions, with environment episodes and notes. ([#21](https://github.com/kirinhcl/diagri/pull/21))
- The wiki is published as a website. ([#23](https://github.com/kirinhcl/diagri/pull/23))
- Export of a frozen snapshot as a training dataset. ([#26](https://github.com/kirinhcl/diagri/pull/26))
- Evidence cards record whether they still hold (superseded, contradicted or retracted) and where they apply. ([#29](https://github.com/kirinhcl/diagri/pull/29))
- Model-run traces and offline replay (`growbridge trace show` and `growbridge trace replay`). ([#30](https://github.com/kirinhcl/diagri/pull/30))
- Guided protocol setup in the workbench, first with fixed steps, then with a one-page AI draft from the research question. ([#35](https://github.com/kirinhcl/diagri/pull/35), [#36](https://github.com/kirinhcl/diagri/pull/36))
- The split deployment: a Raspberry Pi holds the Bluetooth radio and the server reaches it over SSH, with install and deploy scripts. ([#40](https://github.com/kirinhcl/diagri/pull/40))
- No silent refusals, automatic resume after outages and restarts, and automatic irrigation with a pump-off guard on the edge. ([#41](https://github.com/kirinhcl/diagri/pull/41))
- A manual device panel in the workbench: devices by hand, outlets and the pump. ([#43](https://github.com/kirinhcl/diagri/pull/43))
- A Linux sandbox (bubblewrap) for analysis scripts, capped by a systemd user scope. ([#48](https://github.com/kirinhcl/diagri/pull/48))
- Catalog proposals in guided setup; a confirmed entry takes effect at once. ([#50](https://github.com/kirinhcl/diagri/pull/50))
- An operator can end or retry a model task that needs attention. ([#55](https://github.com/kirinhcl/diagri/pull/55))
- Agents can propose factors the device applies, such as a photoperiod. ([#56](https://github.com/kirinhcl/diagri/pull/56))

### Changed

- The console shows operators names, words and human units, and writes its own sentences from the codes the server sends. ([#7](https://github.com/kirinhcl/diagri/pull/7), [#10](https://github.com/kirinhcl/diagri/pull/10))
- Forms, confirmations and model text are written for operators. ([#13](https://github.com/kirinhcl/diagri/pull/13))
- Model calls cache their prompt, and the budget pays cache tokens at their own rates. ([#28](https://github.com/kirinhcl/diagri/pull/28))
- Protection rules take priority on every write path, and handing a stage back makes the same checks as resuming it. ([#33](https://github.com/kirinhcl/diagri/pull/33))
- The light's mains outlet switches with the light, and a stage's approval is renewed after a device capability change. ([#39](https://github.com/kirinhcl/diagri/pull/39))
- An exhaust level below the controller's minimum is never planned or sent. ([#47](https://github.com/kirinhcl/diagri/pull/47))
- The guide drafts the scale from an AI estimate of the standard deviation instead of leaving it empty. ([#49](https://github.com/kirinhcl/diagri/pull/49))

### Fixed

- Follow-ups to the safety work: frozen-reading checks, the close guard and the watchdog latch. ([#3](https://github.com/kirinhcl/diagri/pull/3))
- Follow-ups to the stage auditor, the model roles and the multi-user work. ([#8](https://github.com/kirinhcl/diagri/pull/8), [#9](https://github.com/kirinhcl/diagri/pull/9), [#16](https://github.com/kirinhcl/diagri/pull/16))
- The server refuses the inputs the console forms block, with console and model text follow-ups. ([#15](https://github.com/kirinhcl/diagri/pull/15), [#18](https://github.com/kirinhcl/diagri/pull/18), [#19](https://github.com/kirinhcl/diagri/pull/19))
- Repeated feedback, care and care step ids are refused on input, and a care write's cause names its care rule. ([#22](https://github.com/kirinhcl/diagri/pull/22), [#24](https://github.com/kirinhcl/diagri/pull/24))
- A planner draft naming another project is refused before any check. ([#31](https://github.com/kirinhcl/diagri/pull/31))
- Model roles work on the Anthropic API, and the workbench writes over plain HTTP. ([#34](https://github.com/kirinhcl/diagri/pull/34))
- Follow-ups to the guide's one-page draft: species lookup, synonyms, bounds, accessibility, the kept form and reloading. ([#38](https://github.com/kirinhcl/diagri/pull/38))
- Outage recovery follow-ups: a bounded shutdown, one readiness check, a notice when resume is blocked, and edge corrections. ([#42](https://github.com/kirinhcl/diagri/pull/42))
- A round whose treatment fixes no level is not checked against one. ([#44](https://github.com/kirinhcl/diagri/pull/44))
- Copies of the data folder refuse links and special files instead of following them. ([#45](https://github.com/kirinhcl/diagri/pull/45))
- Model roles name protocols as the workbench does, and hand-measured variables get measurement tasks. ([#46](https://github.com/kirinhcl/diagri/pull/46))
- The bubblewrap sandbox recreates the links on the way to the interpreter. ([#51](https://github.com/kirinhcl/diagri/pull/51))
- A stop that lands just as a transport step ends still cancels it on Python 3.11. ([#52](https://github.com/kirinhcl/diagri/pull/52))
- A model task's alert and a task's deadline alert close once the task no longer waits on a person. ([#53](https://github.com/kirinhcl/diagri/pull/53), [#54](https://github.com/kirinhcl/diagri/pull/54))
- The treatments card keeps each factor's levels, and drafted tents fit the treatments. ([#57](https://github.com/kirinhcl/diagri/pull/57))
- Documentation: the README and the wiki rewritten around DiAGRI, reference pages tested against the code, and notes on the memory and the variable catalog. ([#1](https://github.com/kirinhcl/diagri/pull/1), [#5](https://github.com/kirinhcl/diagri/pull/5), [#20](https://github.com/kirinhcl/diagri/pull/20), [#25](https://github.com/kirinhcl/diagri/pull/25), [#27](https://github.com/kirinhcl/diagri/pull/27), [#32](https://github.com/kirinhcl/diagri/pull/32))
