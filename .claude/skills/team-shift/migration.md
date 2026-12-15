# Migration: bring the existing work into the record

Part of the `team-shift` skill, step 4; the design is spec §11. The first shifts do this before any new feature work. Open PRs (#37, #59, #60, #61 at the start) still go through review and merge as usual; only new features wait.

The work is tracked by the task titled `Migrate ledgers and rulings into the record` (`<M>` below). When you start on it, `python3 scripts/team_record.py update <M> --claims .local/team --area team --shift <shift id>` and `python3 scripts/team_record.py set-state <M> building --note "migration started" --shift <shift id>`. After each source you finish, add a history line, `python3 scripts/team_record.py update <M> --note "read <source>: <n> tasks, <n> drops, <n> decisions" --shift <shift id>`, so the next shift knows where to go on. Read `<M>`'s history first to see what earlier shifts finished.

## Sources

- The exact paths of the private sources are under `## 私有路径` in `<root>/charter.md`: the desktop app's side-session notes folder, `.local/handover/` in the main checkout, and this project's auto-memory folder. Never write these paths into the repository, a commit or a PR; in the record (`--source`, notes) they are fine.
- Every source is read-only. Never edit, move, rename or delete a file in it; the record links to it.
- Read in small pieces: list a folder first, then read each file in chunks of about 60 lines.

## Step 1. Branches, pull requests, worktrees

1. `python3 scripts/team_record.py inventory` and handle every item as SKILL.md step 2 says, until all three "unnamed" lists are empty.
2. For each orphan branch (no PR, or a PR closed without merge), decide:
   - **continue** when the work is still wanted (it matches a spec, a plan, an inbox wish or an open follow-up) and can be brought onto today's `main` without redoing most of it: the task goes to `ready` with a done criterion (or `in-review` if it has an open PR);
   - **abandon** otherwise: `python3 scripts/team_record.py set-state <T> dropped --note "<reason>" --shift <shift id>`.

   Write the reason either way. An abandoned branch may simply stay where it is.
3. Abandoned work is never lost. Before removing any branch or worktree, back up the branch tip and check the backup:

   ```sh
   git -C <main> update-ref refs/backup/team/<b> <b>
   git -C <main> rev-parse refs/backup/team/<b> <b>
   ```

   The two hashes must be equal. Only then `git -C <main> branch -D <b>` (the guard refuses it without the backup).
4. A worktree the team did not create is removed only when all of these hold; with any doubt, keep it and say why in its task:
   - `git -C <wt> status --porcelain --untracked-files=all` prints nothing;
   - its branch is backed up as above (or has no commits beyond `origin/main`);
   - no process is working in it: `lsof -d cwd -Fn 2>/dev/null | grep -F "<wt>"` prints nothing;
   - nothing in it changed in the last 24 hours: `find <wt> -type f -newermt "$(date -v-24H '+%Y-%m-%d %H:%M')" -not -path '*/.git*' -print -quit` prints nothing.

   Then `git -C <main> worktree remove <wt>`; never `--force`. Record it: a task that was only about the worktree is finished, `python3 scripts/team_record.py set-state <T> done --note "worktree removed; branch at refs/backup/team/<b>" --shift <shift id>`; a task whose work goes on without the worktree gets `update <T> --note ...` instead.

## Step 2. Follow-ups

Every follow-up that is not done becomes a task or a drop with a reason. The sources:

1. the follow-up ledgers in the side-session notes, the files in `.local/handover/`, and the project notes (`project_*.md`) in the auto-memory folder;
2. unchecked test-plan items in merged PRs:

   ```sh
   gh pr list --state merged --limit 200 --json number,title,body --jq '.[] | select(.body | test("- \\[ \\]")) | "\(.number) \(.title)"'
   gh pr view <N> --json body --jq .body | grep -n -- '- \[ \]'
   ```

For each item, first check whether it was done after all (`git -C <main> log --oneline origin/main --grep "<keyword>"`, `git -C <main> grep -n "<name>" origin/main`):

- done: `python3 scripts/team_record.py update <M> --note "follow-up already done: <source>: <item> (<commit>)" --shift <shift id>`;
- still wanted: `python3 scripts/team_record.py new-task --title "<English title>" --state idea --why "<source path>: <the item>" --done-when "<observable result>" --area <area> --shift <shift id>`;
- no longer wanted: `python3 scripts/team_record.py update <M> --note "follow-up dropped: <source>: <item>: <reason>" --shift <shift id>`.

## Step 3. Rulings

The ruling ledgers are in the side-session notes and `.local/handover/`. For each ruling:

- still in force: `python3 scripts/team_record.py new-decision --title "<the ruling, short>" --area <area> --source <source path>`, then fill its `## 背景`, `## 决定`, `## 理由` and `## 错了的代价` sections with Edit;
- later overturned: record the original ruling as above, then the ruling that replaced it with `--supersedes <D-id of the original>` and its own source path as `--source`. A superseded decision is never rewritten.

Specs and plans in `docs/superpowers/` stay where they are; a decision links to them, never copies them.

## Step 4. The #59/#61 conflict

#59 and #61 conflict on import lines. Both were opened by the owner's own sessions, so their tasks adopt them (SKILL.md step 2 item 1) and the team may push to their branches. Merge them through SKILL.md step 7 like any PR: merge one, then `gh pr update-branch` the other and resolve the conflict there (import lines in a shared file count as an integration fix the lead may do). If `gh pr view` shows either one as an outside PR after all, do not push to it: block its task as SKILL.md step 2 item 1 says.

## Finish

The migration is finished when all of these hold:

- `python3 scripts/team_record.py inventory` shows three empty "unnamed" lists;
- every source under `## 私有路径`, and the merged PRs' test plans, has a `read <source>` line in `<M>`'s history;
- #37, #59, #60 and #61 each have a task (their review and merge go on under the normal flow);
- `python3 scripts/team_record.py validate` prints nothing.

Then `python3 scripts/team_record.py set-state <M> done --note "迁移四步都已做完" --shift <shift id>` (`done`: record-only work finished, no PR). From then on, SKILL.md step 4 (e) starts new work.
