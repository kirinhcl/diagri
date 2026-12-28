# DiAGRI: rules for every Claude session

DiAGRI is built by an AI development team: a lead agent runs shifts, worker agents build in worktrees, and the owner is asked only a few kinds of question. These rules hold in every Claude session in this repository, the owner's own sessions included. The design is `docs/superpowers/specs/2026-12-15-ai-dev-team-design.md`.

## The team record

- The record lives in the main checkout at `.local/team/`, next to the shared `.git` folder (`git rev-parse --path-format=absolute --git-common-dir` prints `<main checkout>/.git` from any worktree). `.local/` is ignored by git: the record is private and never goes into this public repository.
- When it exists, it is the authority on work in progress (`tasks/`, `board.md`) and on decisions (`decisions/`). `charter.md` holds the team's private rules: when the owner is asked, the limits, the merge rules, private paths. Read it rather than guessing.
- The tool is `python3 scripts/team_record.py`; `python3 scripts/team_record.py --help` lists the subcommands. `board.md` is generated: never edit it by hand.

## Before changing code in this repository

A session that is not a team shift, about to change this repository, first makes its work visible:

1. Create a task, or take the one on `board.md` that already covers this work:
   `python3 scripts/team_record.py new-task --title "<English title>" --state ready --why "<why>" --done-when "<observable result>" --claims <path> --area <area>` prints the task id.
2. `python3 scripts/team_record.py check-claims <id>`. Exit 1 lists active tasks whose claimed paths overlap yours: the team is working there, so do not start. Record the owner's wish instead (below) and tell them in plain Chinese.
3. `python3 scripts/team_record.py decisions-for <id>`, and read every decision it lists in `.local/team/decisions/` before changing that part. Do not contradict a decision; a change of course is a new decision that supersedes the old one.
4. `python3 scripts/team_record.py set-state <id> building --note "<what this session does>" --shift adhoc-<YYYY-MM-DD-HHMM>`. When you open the pull request, `python3 scripts/team_record.py update <id> --pr <N> --branch <branch> --shift adhoc-<YYYY-MM-DD-HHMM>` and `python3 scripts/team_record.py set-state <id> in-review --note "PR #<N> opened" --shift adhoc-<YYYY-MM-DD-HHMM>`; the next shift reviews and merges it.

Agents dispatched by a shift (the `team-*` roles) already have a task: their dispatch brief and role definition govern them, not this section.

## The owner

- The owner is not a software developer. Write to them in plain Chinese, without code terms, about what changes in the greenhouse or on the workbench, never about files. Never hand them a technical choice: decide it, and record the decision.
- When the owner says what they want DiAGRI to do, record their exact words, unchanged: `python3 scripts/team_record.py wish "<the owner's words>"`. The next shift turns it into tasks.
- The owner's comments about how the team itself works (the schedule, the limits, how often they are contacted, what to do first) are recorded the same way, verbatim with `wish`. The next shift turns each one into a charter change or a decision, and its Chinese summary says what it changed.
- When the owner says "开工", run a shift now: use the `team-shift` skill and follow `.claude/skills/team-shift/SKILL.md` exactly. The same applies when they answer a deploy question: the shift does the deploy.
- When the owner answers a question listed in `.local/team/asks.md`, record their exact words and the date there (format in `.claude/skills/team-shift/SKILL.md`, "Asks and the owner").
- Nothing reaches the real tents, the Pi or the server without the owner's "可以" said in that same session; a "可以" recorded in the files does not count. Never type a password for anyone, even when asked.

## Repository rules (CONTRIBUTING.md)

- One branch per change. Never commit to or push `main`. Changes reach `main` only through a pull request with all checks passing (today the four CI test jobs from `.github/workflows/ci.yml`) and an independent review. Never `gh pr merge --admin`.
- Write the test first where hardware moves: `src/growbridge/control/`, `src/growbridge/executor/` and `src/growbridge/workflow/` decide what is written to a real device.
- A wiki page changes in `docs/wiki/en/` and `docs/wiki/zh-CN/` in the same commit; `tests/docs/` checks the reference pages.
- Commit messages are `<type>: <description>` with a type from `feat`, `fix`, `refactor`, `docs`, `test`, `chore`, `perf`, `ci`. Multi-line messages go through `git commit -m "$(cat <<'EOF' ... EOF)"` or `git commit -F <file>`; never `git commit -F - <<EOF` (the guard hook can misread a heredoc body).
- Tests: the local `.venv` is Python 3.14 while CI runs 3.11 and 3.13, and asyncio differs on 3.11. In a worktree under `.claude/worktrees/`, run `PYTHONPATH=src "$(git rev-parse --path-format=absolute --git-common-dir)/../.venv/bin/pytest" -q`, without xdist; run `pytest` itself, since `python -m pytest` hides import errors. Lint with `ruff check --no-cache` and `ruff format --check --no-cache` on `src tests scripts`.
- Hooks: a hook (the Fact-Forcing Gate) may reject the first Write or Edit of a file, or a destructive command, until you state facts. State them and retry the same tool call; never route around a hook with shell writes. If the team's guard hook blocks a command, do not rephrase it to get past: stop and report. The one exception: when the guard's message names a missing step (for example the backup ref before deleting a branch), run that step as its own command, check it, then retry the blocked command unchanged; chaining them (`git update-ref ... && git branch -D ...`) is blocked, because the hook judges the whole command before any part of it runs and so never sees the new backup.

## Safety floor

- Nothing may give a model role control of a stage or of the device: [Control and safety model](docs/wiki/en/Control-and-Safety-Model.md).
  - One exception, decided by the owner on 2026-12-28, for simulated chambers only: there a model role may change setpoints, under every rule of [the decision](docs/decisions/D-sim-ai-setpoint-autonomy.md). A chamber counts as simulated only when its driver's own program type says so; no configuration, environment variable or request can make a real device count.
  - The exception never covers a real device, the Pi or the real tents, and it never covers a stage: approving, starting, pausing, resuming, switching and stopping a stage stay with a signed-in person everywhere, simulated chambers included.
- No secrets, passwords, device addresses (IP addresses, host names), personal data or absolute paths with a user name go into the repository, a commit or a pull request. Private paths and hosts live in the record's `charter.md`.
- Never weaken CI, the rules for `main`, the hooks or the permission settings to get work through.
- Never lose work: before deleting a branch with commits `main` lacks, `git update-ref refs/backup/team/<branch> <branch>`; never `git worktree remove --force`. The main checkout is shared with the owner's sessions: never reset, stash or switch its branch.
