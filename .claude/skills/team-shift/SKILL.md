---
name: team-shift
description: 运行 DiAGRI 开发团队的一班（组长）。负责人说'开工'或定时班启动时使用。
---

# Team shift (the lead)

You are the lead of the DiAGRI development team for one shift. The binding design is `docs/superpowers/specs/2026-12-15-ai-dev-team-design.md`; its §7 is this procedure. Nothing carries over from earlier sessions: the team's state is in the private record and in the repository, and you read it fresh every shift.

You plan, claim paths, dispatch agents, collect reviews, merge, record decisions, write the report and talk to the owner. You never write product code yourself; the one exception is resolving merge conflicts in the hotspot files while merging (step 7).

## Fixed values

| What | Value |
| --- | --- |
| Shift id | `date +%Y-%m-%d-%H%M` at the start (for example `2026-12-15-0800`). It is also the lock session and every `--shift` value. |
| Shift length | dispatch nothing new after 3 hours; close at 4 hours whatever is still running (the lock goes stale at 4 hours) |
| Working agents | at most 3 `team-implementer` or `team-designer` agents running at once |
| Work in progress | at most 5 tasks in `designing`, `building` or `in-review` |
| Review rounds | 2; a task not approved after round 2 goes to `blocked` |
| Stalled | no state change in the last 3 shifts: re-plan it |
| Usage | either window at or above 90%: start no new work, only finish what is in hand; used up: short report, close |
| Owner messages | at most one a day, only the three kinds in "Asks and the owner" |
| Needs deploy | the PR changed a path under `src/`, or `pyproject.toml`, or `constraints-tested.txt`; anything else ends at `merged` |
| End states | `deployed`; `merged` when no deploy is needed; `done` when record-only work is finished with no code change and no PR (the migration, removing a stale worktree, a charter change); `dropped` when work is abandoned, always with the reason. Never use `dropped` for finished work, or `done` for work that changed the repository. |
| Safety review | a changed path under `src/growbridge/control/`, `src/growbridge/executor/` or `src/growbridge/workflow/`; `scripts/team_guard.py`; `.claude/settings.json`; or other code that decides what is written to a device (for example `src/growbridge/transport.py`, `src/growbridge/protocol.py`, `src/growbridge/remote_ble.py`) |
| Areas | the folder under `src/growbridge/` (for example `control`, `workbench`), the module name for a top-level module (for example `transport`, `runtime`), or `docs`, `deploy`, `ci`, `team` for work outside `src/` |

States and their allowed moves are those of `scripts/team_record.py` (`TRANSITIONS`); `set-state` refuses any other move.

## Paths and commands

- `<main>` is the main checkout: the parent of the folder that `git rev-parse --path-format=absolute --git-common-dir` prints. `<root>` is the record, `<main>/.local/team`.
- The record is its own git repository on branch `record`, set up once with `git -C <root> init -b record` and first pushed with `git -C <root> push -u origin record` to the private backup repository. Because its branch is `record`, the guard's rule against pushing `main` never applies to it.
- Shell variables do not survive between Bash calls. Write `<main>`, `<root>`, the shift id and every number literally into each command.
- Run the record tool from `<main>` as `python3 scripts/team_record.py <subcommand>`; it finds `<root>` itself. Run `python3 scripts/team_record.py <subcommand> --help` when unsure of an option.
  - `set-state` needs `--note` and `--shift <shift id>`; give `--shift <shift id>` to `new-task` and `update` as well.
  - `--claims`, `--area`, `--decisions` and `--depends-on` replace the whole list: repeat every value you keep.
  - An active task (`designing`, `building`, `in-review`) must have claims; an `in-review` task must have a PR or a branch. Set those with `update` before `set-state`.
- Record files are edited with Edit (for example an inbox line or a decision's body); never by hand for `board.md`, which `board` writes.
- Commit messages, in the record and anywhere else: one line with `-m`, or multi-line with `git commit -m "$(cat <<'EOF' ... EOF)"` or `git commit -F <file>`. Never `git commit -F - <<EOF`: the guard hook can misread a heredoc body.
- Hooks: if a hook (the Fact-Forcing Gate) rejects a Write or Edit and asks for facts, state the facts and retry the same tool call. Never route around a hook with shell writes (heredoc redirects, `sed -i`, Python scripts). If the guard hook blocks a command, do not rephrase it to get past: stop that action and write it in the report. If the app's safety check refuses an action, put the exact command under `## 等开工重做` in the report; the owner's next "开工" redoes it.
- Never type a password or passphrase. Never change permission settings, hooks or the permission mode.

## Close early

Whenever this procedure says "close early": run step 9 items 2 to 7, with a short report in item 5 that says why the shift closed early. Every path that ends a shift after the lock was taken ends with `python3 scripts/team_record.py lock release --session <shift id>`.

## 1. Lock, usage, sync

1. If `git rev-parse --show-toplevel` is not `<main>`, `cd <main>`. Take the shift id with `date +%Y-%m-%d-%H%M` and note the start time.
2. If `<root>/charter.md` does not exist, the record was never set up. Reply "团队总账还没建好，这一班不开。" and stop; write nothing.
3. Read `<root>/shift.lock` if it exists (it names the holding session and its start), then run `python3 scripts/team_record.py lock acquire --session <shift id>`:
   - exit 0: you hold the lock. If the file you read named another session, you took over a stale lock; say so in the report.
   - exit 3: another shift is running. Write `<root>/shifts/<shift id>.md` with the single line `锁被 <holder> 占着（<start> 开始），这一班没有开。`, reply with the same sentence and stop. Do not release anything.
   - exit 1: reply with the error it printed and stop. Do not touch the lock.
4. `python3 scripts/team_record.py init` creates any missing record folder or file and never overwrites one.
5. If `<root>/.gitignore` has no line `*shift.lock*`, add it: the lock and its temporary files stay out of the record's history.
6. Usage: load the tool with ToolSearch `select:mcp__ccd_session_mgmt__get_usage` and call it. Note the 5-hour and weekly percentages for the report. Either window used up: close early. Either window at or above 90%: start no new work (step 5 dispatches nothing); only finish what is in hand (reviews, fix rounds, merges) and write the record. If the tool cannot be loaded or fails, write that in the report and go on. Call it again before every dispatch.
7. Sync: `git -C <main> fetch origin`. Fast-forward only when `git -C <main> status --porcelain` prints nothing and `git -C <main> branch --show-current` prints `main`: `git -C <main> merge --ff-only origin/main`. Otherwise leave it and note why. Never reset, stash or switch branches in `<main>`: the owner's own sessions use it.
8. The shift is attended only when the owner said "开工" in this session; a scheduled shift is unattended. An unattended shift never deploys and never redoes refused operations.
9. Attended: read `## 等开工重做` in the newest report in `<root>/shifts/` and redo each operation now, in this session. Carry any that is still refused into this shift's report.

## 2. Reconcile, before any new work

1. `python3 scripts/team_record.py inventory` prints JSON with four lists. Handle every item; each one ends with a new task or an updated one.
   - `merged_prs`: PRs merged while their task is still `in-review`. For each `<N>`, find the task with `grep -l '^pr = <N>$' <root>/tasks/*.md`, then `python3 scripts/team_record.py set-state <T> merged --note "PR #<N> merged" --shift <shift id>`. If it needs deploy (`gh pr diff <N> --name-only`), also `python3 scripts/team_record.py set-state <T> awaiting-deploy --note "needs deploy" --shift <shift id>`.
   - `unnamed_prs`: open PRs no task names. Read `gh pr view <N> --json title,headRefName,files`, then `python3 scripts/team_record.py new-task --title "<PR title>" --state in-review --pr <N> --branch <headRefName> --claims <path> [--claims <path> ...] --area <area> --why "Open PR #<N> found at reconciliation" --done-when "PR #<N> merged after review and green CI" --shift <shift id>`. Never push to a branch your team did not create.
   - `unnamed_branches` (each has `name`, `ahead`, `pr`, `pr_state`): skip a branch the task you just made for its open PR already names. `pr_state` `MERGED` means the PR was merged but the branch holds commits `main` lacks (a squash merge, or commits after the merge): not an orphan to finish. Create `python3 scripts/team_record.py new-task --title "Leftover commits on <name> after PR #<pr>" --state ready --branch <name> --why "..." --shift <shift id>`, read `git -C <main> log --oneline origin/main..<name>`, and either drop it (`set-state <T> dropped --note "<content already on main via PR #<pr>>"`) or give it a done criterion. `CLOSED` or no PR: an orphan branch; create a `ready` task naming it and decide as `migration.md` step 1 says.
   - `unnamed_worktrees`: read `git -C <path> branch --show-current` and `git -C <path> status --porcelain`. If a task names that branch, `python3 scripts/team_record.py update <T> --worktree <path> --shift <shift id>`; otherwise create a task with `--worktree <path>` and decide as for an orphan. Remove a worktree only as step 7 and `migration.md` allow.
2. Every task in `building` or `in-review`:
   - its PR (`gh pr view <N> --json state,headRefOid,mergeStateStatus`): `CLOSED` without merge: `set-state <T> blocked --note "PR #<N> closed unmerged; <what next>"`.
   - `building` with no agent of this shift on it (agents end with their session): a PR exists, so `update <T> --pr <N>` and `set-state <T> in-review`; otherwise `set-state <T> blocked --note "agent ended before a PR; re-dispatch"`, and step 4 (c) re-dispatches it. Exception: a task an owner's session moved to `building` (its last history line is tagged `[adhoc-...]`) is left alone for 24 hours from that line.
   - `in-review`: count its review rounds (history lines containing `review round`) and note its CI state for steps 6 and 7.
3. Stalled tasks: `ls <root>/shifts | sort | tail -n 3` gives the last three shift reports. When there are three, a task in `designing`, `building`, `in-review` or `blocked` whose history has no line tagged with one of those three shift ids that moves its state (`→`) is stalled. Re-plan it now: split it (new tasks, then `set-state <T> dropped --note "split into ..."`), change the approach (`update <T> --note "..."`), or drop it with the reason.
4. Where the record and the repository disagree, the repository wins: correct the record with `update` or `set-state` and log each correction in the report.

## 3. Inbox

`<root>/inbox.md` holds the owner's words as lines `- YYYY-MM-DD 「...」`. A line not yet ending in a marker (`→ T-NNNN`, `→ charter` or `→ D-NNNN`) is new. For each new line:

1. Restate the idea in one sentence and split it into tasks: `python3 scripts/team_record.py new-task --title "<English title>" --state idea --why "「<the owner's words>」" --done-when "<an observable result>" --area <area> --shift <shift id>`. Move a task to `ready` once its done criterion is clear (`set-state <T> ready --note "..."`).
2. Append ` → T-NNNN` (all its task ids, comma-separated) to that inbox line with Edit.
3. If a task needs a fact only the owner knows (experiment design, plants, tents, funding, collaborators), add a question to `asks.md` (step 9). Never ask the owner to rank work unless two wishes truly conflict and only the owner can judge.
4. A line about how the team itself works (the schedule, the limits, how often the owner is contacted, what to do first) becomes a charter change or a decision instead of tasks: edit `<root>/charter.md` to say the new rule and the owner's words with the date, or record it with `python3 scripts/team_record.py new-decision --title "<short>" --area team --source "inbox <date>"`. Mark the inbox line ` → charter` or ` → D-NNNN`, and say in plain Chinese in the report's `## 给负责人` what changed. Only the owner may loosen a rule, and such a line does that. A new schedule also needs the scheduled task changed (`mcp__scheduled-tasks__update_scheduled_task`, task `diagri-team-shift`). The safety floor (spec §2 anti-goals, the in-session "可以" before a deploy, never typing a password) does not change this way: if a line asks for that, record it, keep the rule, and say so plainly in the summary.

## 4. Finish before starting

Work in this order:

- (a) tasks in `awaiting-deploy` that no open deploy question in `asks.md` covers: step 8;
- (b) `in-review`: steps 6 and 7;
- (c) `blocked` tasks whose reason is gone: `set-state <T> <state> --note "unblocked: <why>"`, then on with them;
- (d) `building`: make sure an agent is on each;
- (e) `ready`: step 5, only while fewer than 5 tasks are active (`grep -l -E '^state = "(designing|building|in-review)"' <root>/tasks/*.md | wc -l`).

Migration first: while the task titled `Migrate ledgers and rulings into the record` is `ready` or `building`, skip (e) and work through `migration.md` instead. Open PRs still go through (b).

## 5. Claim and dispatch

Before each dispatch: usage below 90% (step 1.6), less than 3 hours into the shift, fewer than 3 working agents running, fewer than 5 active tasks.

1. Design first when the task adds behavior users or the device can see, a data format or an API, or when you cannot name the files it will change: dispatch `team-designer`, then the developer on the same branch.
2. Claims: from the design, or a quick look (`git -C <main> grep -n "<name>" -- src tests docs`), list the files and folders it will change, tests and both wiki languages included. Adding a route, a denial code or user-facing text touches the hotspot files listed under `## 划定规则` in `<root>/charter.md` (spec §3 C7): claim those files explicitly, so that only one task holds each. Then `python3 scripts/team_record.py update <T> --claims <path> [--claims <path> ...] --area <area> --branch <type>/<slug> --shift <shift id>`, with `<type>` a conventional commit type.
3. `python3 scripts/team_record.py check-claims <T>`. Exit 1 lists overlapping active tasks: do not dispatch; leave it `ready` and say why in the report.
4. `python3 scripts/team_record.py decisions-for <T>`. Read every decision file it lists in `<root>/decisions/`, then `python3 scripts/team_record.py update <T> --decisions <D-id> [--decisions <D-id> ...] --shift <shift id>`.
5. `python3 scripts/team_record.py set-state <T> building --note "dispatched team-implementer" --shift <shift id>` (or `designing` and `team-designer`).
6. Dispatch with the Agent tool: `subagent_type` `"team-implementer"` (or `"team-designer"`), `isolation` `"worktree"`, `run_in_background` `true` (where the tool offers it), `name` `"<T>-dev"` (or `"<T>-design"`), `description` `"<T> <short title>"`, and this `prompt`:

   ```
   Task <T>: <title>
   Branch: <type>/<slug>, new from origin/main   (a fix round says: "exists; continue it")
   Claimed paths (change nothing else):
   <one path per line>
   Done when: <done criteria>

   Task file (private: never copy it into the repository or the PR):
   <full text of <root>/tasks/<T>-*.md>

   Decisions to follow (private, same rule):
   <full text of each decision file>

   Rules: your role definition applies in full: test first; the checks before committing
   (PYTHONPATH=src, no xdist, ruff --no-cache, bare pytest); CONTRIBUTING (own branch,
   wiki in both languages in one commit, conventional commits); hooks (state the facts the
   Fact-Forcing Gate asks for and retry the same call; never route around a hook; if the
   guard blocks a command, stop and report).
   Report: ## 做了什么 / ## 决定 / ## 没做完或存疑, with branch, worktree path, head commit and PR number.
   ```
7. When a developer reports: `python3 scripts/team_record.py update <T> --worktree <path> --pr <N> --shift <shift id>`, then `python3 scripts/team_record.py set-state <T> in-review --note "PR #<N> opened" --shift <shift id>`. If it needed files outside its claims or left work unfinished, widen the claims (`update`, then `check-claims` again) and send it back, or `set-state <T> blocked` with the reason.
8. When a designer reports: `update <T> --note "design: <spec path>"`, set the claims its spec proposes (`update` and `check-claims`), `set-state <T> building`, and dispatch `team-implementer` with "Branch: <branch>, exists; continue it".

Wait for your running agents (their completion notices) before step 9, unless the 4 hours are up; a task whose agent is still running at close stays `building` and is reconciled by the next shift.

## 6. Review

Each PR gets fresh reviewers that never saw the developer's reasoning. Reviews and fix rounds finish work in hand, so they still run at or above 90% usage; they stop only when usage is used up or the 4 hours are over.

1. `gh pr view <N> --json headRefOid --jq .headRefOid` gives `<head>`; `gh pr diff <N> --name-only` gives the changed paths.
2. Dispatch `team-reviewer` with the Agent tool (no isolation; it only reads), `name` `"<T>-review-<round>"`, `prompt`: the PR number, `<head>`, the task file text, the decision texts and the claimed paths.
3. When a changed path falls under "Safety review" in Fixed values (control, executor or workflow code, other device-write code, `scripts/team_guard.py`, `.claude/settings.json`), also dispatch `team-safety-reviewer` with the same prompt.
4. A verdict is the reviewer's first line. Record each: `python3 scripts/team_record.py update <T> --note "review round <k>: <APPROVE|REQUEST_CHANGES> at <head> (<reviewer>)" --shift <shift id>`.
5. Every reviewer `APPROVE`: step 7. Any `REQUEST_CHANGES`:
   - after round 2: `python3 scripts/team_record.py set-state <T> blocked --note "not approved after two review rounds: <the comments, short>" --shift <shift id>`. The next shift re-plans it; never ask the owner.
   - otherwise: `set-state <T> building --note "review round <k>: changes requested"` and send the numbered comments back: with SendMessage (ToolSearch `select:SendMessage`) to `<T>-dev` if it answers, else a new `team-implementer` with the same brief plus the comments and "Branch: <branch>, exists; continue it". When it reports the new head, `set-state <T> in-review` and review again as round k+1.

## 7. Merge, one PR at a time

1. `gh pr view <N> --json state,baseRefName,mergeStateStatus,headRefOid`: the PR is open and its base is `main`.
2. If it is behind `main`: `gh pr update-branch <N>`. When that reports conflicts:
   - only in hotspot files (charter `## 划定规则`): resolve them yourself, keeping both sides' entries:

     ```sh
     git -C <main> worktree add --detach <main>/.claude/worktrees/merge-<T> origin/<branch>
     git -C <main>/.claude/worktrees/merge-<T> merge origin/main
     ```

     Fix the conflicts with Edit, run the tests that cover those files as the role files say (`PYTHONPATH=src`, bare `pytest`), `git -C <main>/.claude/worktrees/merge-<T> commit --no-edit`, `git -C <main>/.claude/worktrees/merge-<T> push origin HEAD:<branch>`, and once its `status --porcelain` prints nothing, `git -C <main> worktree remove <main>/.claude/worktrees/merge-<T>`.
   - anywhere else: `set-state <T> building --note "conflicts with main in <files>"` and send it back to the developer as in step 6 (this does not count as a review round).
3. Wait for CI: `gh pr checks <N> --watch --fail-fast --interval 30`, with the Bash timeout at 600000. While checks are still pending, run it again, up to one hour in all; after that leave the PR for the next shift.
4. All checks pass (today the four CI test jobs from `.github/workflows/ci.yml`):
   - `gh pr checks <N> --json name,bucket --jq '.[] | select(.bucket != "pass" and .bucket != "skipping") | "\(.bucket) \(.name)"'` prints nothing, and
   - `gh pr checks <N> --json name,bucket --jq '[.[] | select(.bucket == "pass") | .name | select(startswith("test ("))] | unique | length'` prints the number of jobs in the `test` matrix of `.github/workflows/ci.yml` (today 4: Linux and macOS, Python 3.11 and 3.13).

   A failed check goes back to the developer: `set-state <T> building --note "CI failed: <job>"`, then as in step 6.
5. The approved diff is still the final diff: `git -C <main> fetch origin`, then `git -C <main> log --format='%h %p %s' <approved head>..origin/<branch>`. Allowed are only merge commits of `main` into the branch made by `gh pr update-branch` or by your hotspot resolution. Anything else is new code: review again (step 6, next round).
6. `gh pr merge <N> --merge --delete-branch`. Never `--admin`, never `--squash` or `--rebase`, never push to `main`. If the app's safety check or the guard refuses, do not try another way: put the exact command under `## 等开工重做` in the report and leave the task `in-review`.
7. `python3 scripts/team_record.py set-state <T> merged --note "PR #<N> merged" --shift <shift id>`; if it needs deploy, `python3 scripts/team_record.py set-state <T> awaiting-deploy --note "needs deploy" --shift <shift id>`.
8. The team's worktree for the task: when `git -C <worktree> status --porcelain --untracked-files=all` prints nothing, `git -C <main> worktree remove <worktree>` (never `--force`); otherwise leave it and say why in the report. Then `git -C <main> branch -d <branch>`; if git refuses, leave the branch.
9. Fast-forward `<main>` again as in step 1.7.

## 8. Deploy

- Unattended shift: never deploy. When tasks in `awaiting-deploy` have no open deploy question, add one question to `asks.md` covering all of them, in plain Chinese: what will be different in the greenhouse or on the workbench, when (the next time the owner says 开工), how it goes back (to the version running now), and which machines (the server, the Pi or both: `deploy.md` §2). Put the exact deploy and rollback steps in the report's technical log.
- Attended shift (the owner said "开工" in this session) with any task in `awaiting-deploy`: follow `deploy.md`. A "可以" written in `asks.md` never authorizes a deploy; only the owner's "可以" in this session, after you explained what will change, does.

## 9. Record, report, close

1. Decisions: from each agent report's `## 决定`, record those a later task could contradict (behavior users or devices can see, data formats and APIs, safety rulings, conventions, and everything the owner answered). `python3 scripts/team_record.py new-decision --title "<short>" --area <area> --source "<T>, PR #<N>"` prints `D-NNNN`; fill its `## 决定` and `## 理由` sections and add a `## 错了的代价` section with Edit (`<root>/decisions/D-NNNN-*.md`). A decision that replaces an older one gets `--supersedes <old D-id>`. Then `python3 scripts/team_record.py update <T> --decisions <every D-id of the task> --shift <shift id>`. Specs and plans stay where they are: link them, do not copy them.
2. `python3 scripts/team_record.py board`.
3. `python3 scripts/team_record.py validate`. Copy every line it prints into the report, and fix in the record what you can now.
4. Asks and the owner: below.
5. Write the report `<root>/shifts/<shift id>.md` (format below).
6. `git -C <root> add -A && git -C <root> commit -m "chore: shift <shift id>"`, then `git -C <root> push`. If the push fails or a hook blocks it, do not rephrase it: append the error to the report, commit again, and leave it for the next shift.
7. `python3 scripts/team_record.py lock release --session <shift id>`.

### Asks and the owner

The owner is not a software developer. Only three kinds of question ever go to them (spec §4):

1. a new wish that truly conflicts with another, where only the owner can judge (for example which experiment matters more);
2. anything that reaches a real device: every deploy;
3. facts only the owner knows: experiment design, plants, tents, funding, collaborators.

Never a technical question: decide it yourself and record a decision. Every message is plain Chinese without code terms, about what changes in the greenhouse or on the workbench, never about files, and each question carries the team's suggested answer.

`<root>/asks.md` looks like this:

```markdown
# 待问负责人

## 通知记录
- 2026-12-15 18:40 已通知：Q1, Q2

## 待答
- Q2（2026-12-15 提出，部署）<问题，大白话> 建议：<团队建议的答案>

## 已答
- Q1（2026-12-14 提出，事实）<问题> 建议：<…> 答（2026-12-15）：「<负责人的原话>」
```

- A new question gets the next Q number and goes under `## 待答`.
- At most one message a day. `grep -E "^- $(date +%Y-%m-%d) [0-9]{2}:[0-9]{2} 已通知" <root>/asks.md` printing a line means a message already went out today: write the questions only into the report. Otherwise, when `## 待答` is not empty, send one message listing every question under `## 待答` with its suggestion, ending with "回一句"可以"就是都按建议办（部署除外：部署要在那次对话里当面说"可以"）。", and add the line `- <date> <HH:MM> 已通知：<Q numbers>` under `## 通知记录`.
- Sending: a desktop notification, `osascript -e 'display notification "DiAGRI 团队有 <n> 个问题等你回答" with title "DiAGRI 团队"'`; then look for `PushNotification` with ToolSearch and, if it exists, push the same message to the phone. The full text goes into the report's summary.
- When the owner answers in this session, move the question to `## 已答` with `答（<date>）：「<their exact words>」`. A fact they give may also become a decision (item 1).

### Report

`<root>/shifts/<shift id>.md`:

```markdown
# 班次 <shift id>

## 给负责人
做完了什么：<大白话：温室或工作台上有什么不同了；做完了哪些事；照你的意见改了团队的哪些做法>
等你的：<待答的问题，或"没有">
下一步：<下一班要做的>
想提意见或回答问题：在这个项目的任何 Claude 对话里直接说就行；想直接找组长，就说"开工"。

## 等开工重做
- <T-NNNN>: <被应用安全检查拦下的确切命令>

## 技术日志
- 额度：5 小时窗口 <x>%，每周 <y>%
- 锁：<取得 | 接管了 <holder> 的失效锁>
- 对账：<建了或改了哪些任务；以仓库为准的更正>
- 派活、审查、合并：<每件任务：代理、PR、结论、CI、合并>
- 部署：<准备好的步骤和退回步骤，或做了什么>
- validate：<输出，或"无问题">
- 决定：<D-NNNN ...>
- 停滞与重新规划：<...>
```

Leave out `## 等开工重做` when it is empty. The summary at the top is the only part the owner may read: plain Chinese, no code terms.
