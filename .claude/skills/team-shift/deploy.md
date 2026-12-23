# Deploy (attended shifts only)

Part of the `team-shift` skill, step 8. A deploy restarts the service that runs the owner's experiments, so it happens only here, in a session the owner is in. The upgrade order and checks follow "升级到边缘协议 2" and "回滚服务器" in `deploy/SPLIT-DEPLOYMENT.zh-CN.md`.

## 0. When you may deploy

Everything in this file, reading included, runs only in an attended session; an unattended shift never contacts the server or the Pi (SKILL.md step 8). First run §1 and §2: they only read (the server through the Terminal panel, as everywhere below) and change nothing on any machine. A deploy ships all of `main` up to `<sha>`, not only the tasks in `awaiting-deploy`, and §1 lists what that is, changes merged outside the team included. Then all of these must hold before §3, or you do not deploy:

1. The owner is in this session: they said "开工" here, or answered the deploy question here. A scheduled (unattended) shift never deploys.
2. You told them, in one plain-Chinese message, everything this deploy ships: one line for each merged pull request §1 lists, saying what will change in the greenhouse or on the workbench (a PR no task tracks is explained the same way); which machines (the server, the Pi or both: §2); that the service restarts (a short gap in recording); and how it goes back (to the version running now). On the first team deploy, the same message also lists the steps (below).
3. After that message, the owner replied "可以" in this session. A "可以" in `asks.md`, in another session or in the scheduled prompt does not count.

Then, in `asks.md`, move the deploy question to `## 已答` with their words and the date.

### The first team deploy

This method has not yet run on the real machines. If no task has reached `deployed` yet (`grep -rl --include='*.md' '^state = "deployed"' <root>/tasks` prints nothing), this is the first team deploy, and three more rules hold:

1. In the step 0 message, after the list of changes, show the owner the exact steps you will run, in plain Chinese, one line each (for example "在服务器上先停下服务，把现在的数据整个复制一份"). Their "可以" in step 0 must come after that list.
2. Keep every backup and rollback step below (the data copy and the `~/diagri-rollback/<stamp>` copy in steps 4 and 5, step 6 ready to run). Skip none of them.
3. Mark a task `deployed` (step 7) only after every check in step 5 has passed: `EDGE_PROTOCOL` on the Pi, `systemctl --user status diagri`, `Edge connected` in the journal, and the workbench answering HTTP 200.

## 1. Connect, read what runs now and what ships (read-only)

- The Bash tool cannot reach the server or the Pi: they are on a private network. Run every command on them through the Terminal panel: load `mcp__terminal__run_in_terminal` and `mcp__terminal__read_terminal` with ToolSearch, run a command with the first, read its output with the second (`wait_for_output_ms` for slow commands).
- **Stop at the first failure.** Run each command of steps 3 to 7 on its own and read its output and exit status before the next (`echo "exit $?"` right after it shows the status). A non-zero exit, an error message or output other than the expected one means: run nothing further in that block, do what the step says for a failure at that point, tell the owner in plain Chinese and write it in the report.
- Below, `<server>` is the server alias and `<pi>` the Pi alias from `<root>/charter.md` `## 部署连接` (SSH aliases set up on this Mac; the Pi is reached through the server). Use only those aliases, read from the charter each time: never write an alias, a machine's address, its real host name or a user name into the repository, a commit or a PR.
- The team's SSH key lets `ssh <server>` and `ssh <pi>` connect without a password. Check it first in the Terminal panel: `ssh <server> 'systemctl --user is-active diagri'` and `ssh <pi> 'true'`. Run the "on the server" and "on the Pi" commands below either inside an `ssh <server>` (or `ssh <pi>`) session in a Terminal tab, or one at a time as `ssh <server> '<command>'`.
- Fallback, only when the key fails and a password prompt appears: write to the owner "终端里在要登录密码，请你在 Terminal 面板里自己输入，输完告诉我。", then wait (read the terminal again with `wait_for_output_ms`) and go on in that open connection. Never type a password or put one in a command, even when asked. The key does not replace the owner's "可以": step 0 still holds.
- On the server: `grep -E '^(port|lan_bind|lan_port)[[:space:]]*=' ~/.config/diagri-server/config.toml`. `<port>` is the value of `port` (8766 when there is no `port` line): the service listens on `127.0.0.1:<port>`, and only there when `lan_bind` and `lan_port` are not both set; with both set, it also listens on `<lan_bind>:<lan_port>` for the on-site entry. The check in step 5 uses `127.0.0.1:<port>`, never the on-site port.
- On the server, in the Terminal panel: `cat ~/diagri-server/DEPLOYED_FROM.txt`. The commit it names last for the server is `<previous>`; the one for the Pi is `<pi-previous>`. These are the rollback targets: write both into the shift report before you change anything.
- On the Mac (Bash): `git -C <main> fetch origin`; `<sha>` is `git -C <main> rev-parse origin/main` and `<short>` is `git -C <main> rev-parse --short origin/main`. Every task in `awaiting-deploy` must be in it: `git -C <main> merge-base --is-ancestor $(gh pr view <N> --json mergeCommit --jq .mergeCommit.oid) <sha>` exits 0 for each task's PR `<N>`.
- If `git -C <main> cat-file -e <previous>^{commit}` (or the same for `<pi-previous>`) fails, the running version is not a commit you know: stop. Tell the owner in plain Chinese that the deploy is paused and why, and write it in the report.
- What ships, on the Mac: `git -C <main> log --first-parent --oneline <previous>..<sha>`, and when §2 puts the Pi in the deploy, `git -C <main> log --first-parent --oneline <pi-previous>..<sha>` as well (most of its lines repeat). Each line is one change that reached `main`. A line `Merge pull request #<N> from ...` is PR `<N>`: read `gh pr view <N> --json title,body` and say in plain Chinese what it changes, whether a task tracks it or not. A line without a PR number is a commit made on `main` directly: explain it from `git -C <main> show --stat <hash>`. Every line goes into the step 0 message, and the full list into the report's technical log.

## 2. Which machines

- The Pi runs `python -m growbridge.remote_ble`, which loads the package's `__init__.py`, then `remote_ble.py`, `transport.py`, `archive/__init__.py`, `archive/ids.py` and `protocol.py` (`tests/team/test_deploy_pi_files.py` checks this list). The Pi is in this deploy only if this prints something:

  ```sh
  git -C <main> diff --name-only <pi-previous> <sha> -- src/growbridge/__init__.py src/growbridge/remote_ble.py src/growbridge/transport.py src/growbridge/archive/__init__.py src/growbridge/archive/ids.py src/growbridge/protocol.py pyproject.toml constraints-tested.txt
  ```

  The list only decides whether the Pi is in the deploy. When it is, the Pi always gets the whole `src` folder (steps 3 and 4), never single files: these files import each other, and a new one beside an old one can keep the Pi's program from starting.

- The server is in it if `git -C <main> diff --name-only <previous> <sha> -- src pyproject.toml constraints-tested.txt` prints something.
- Order: **the Pi first, then the server** (an older edge would make the new server refuse every pump run with `edge_guard`).

## 3. Pack and copy the code

The installed tree holds exactly what `scripts/deploy_split.py` packs (`source_archive`). On the Mac, with `<scratch>` your session's scratch folder:

```sh
git -C <main> archive --format=tar.gz -o <scratch>/diagri-<short>.tar.gz <sha> pyproject.toml README.md LICENSE constraints-tested.txt src scripts/bootstrap_split.py
```

For each machine in the deploy (`<dest>` is `<pi>` or `<server>`), in the Terminal panel on the Mac:

```sh
ssh <dest> 'mkdir -p ~/diagri-releases/<short>'
scp <scratch>/diagri-<short>.tar.gz <dest>:diagri-releases/
ssh <dest> 'tar -xzf ~/diagri-releases/diagri-<short>.tar.gz -C ~/diagri-releases/<short>'
```

A failure here has changed nothing that runs: stop, leave `~/diagri-releases/` as it is, and report.

Below, `<stamp>` is `date +%Y%m%d-%H%M` taken once, written literally.

## 4. The Pi (only if it is in the deploy)

On the Pi, one command at a time; the right column is what to do if that command fails:

| # | Command | If it fails |
| --- | --- | --- |
| P1 | `mkdir -p ~/diagri-rollback/<stamp>` | nothing changed: stop, report |
| P2 | `mv ~/diagri-edge/src ~/diagri-rollback/<stamp>/src` | nothing changed (check `ls ~/diagri-edge/src`): stop, report |
| P3 | `cp -a ~/diagri-edge/pyproject.toml ~/diagri-edge/constraints-tested.txt ~/diagri-rollback/<stamp>/` | `mv ~/diagri-rollback/<stamp>/src ~/diagri-edge/src`, stop, report |
| P4 | `cp -a ~/diagri-releases/<short>/. ~/diagri-edge/` | restore the Pi (step 6, Pi), stop, report |
| P5 | only if `pyproject.toml` or `constraints-tested.txt` changed between `<pi-previous>` and `<sha>`: `~/diagri-edge/.venv/bin/python -m pip install -c ~/diagri-edge/constraints-tested.txt -e ~/diagri-edge` | restore the Pi (step 6, Pi, with its `pip install`), stop, report |

Check: `grep -n "^EDGE_PROTOCOL" ~/diagri-edge/src/growbridge/remote_ble.py` on the Pi prints the same line as `git -C <main> show <sha>:src/growbridge/remote_ble.py | grep -n "^EDGE_PROTOCOL"` on the Mac. If it does not: restore the Pi from `~/diagri-rollback/<stamp>` (step 6, Pi), leave the server untouched (skip step 5), set each task `blocked` as step 6 says, and report. The Pi has no service of its own: the server's next connection starts the new code.

A failure in step 4 always ends the deploy before step 5: the server keeps running its current version.

## 5. The server

On the server, one command at a time (the data backup is the one "回滚服务器" asks for; the scheduled backups in `~/diagri-backups/` cannot replace it). "Restart the old service" means `systemctl --user start diagri`, then check 1 below. If the Pi was upgraded in step 4 and the server step fails, the Pi stays on the new version (an older server works with a newer edge; that is why the Pi goes first): say so in the report.

| # | Command | If it fails |
| --- | --- | --- |
| S1 | `systemctl --user stop diagri` | swap no code. If `systemctl --user is-active diagri` no longer prints `active`, restart the old service. Stop, report |
| S2 | `cp -a ~/.local/share/diagri-server ~/diagri-predeploy-<stamp>` | swap no code; restart the old service; name the partial copy in the report; stop |
| S3 | `mkdir -p ~/diagri-rollback/<stamp>` | restart the old service, stop, report |
| S4 | `mv ~/diagri-server/src ~/diagri-rollback/<stamp>/src` | check `ls ~/diagri-server/src`; restart the old service, stop, report |
| S5 | `cp -a ~/diagri-server/pyproject.toml ~/diagri-server/constraints-tested.txt ~/diagri-rollback/<stamp>/` | `mv ~/diagri-rollback/<stamp>/src ~/diagri-server/src`, restart the old service, stop, report |
| S6 | `cp -a ~/diagri-releases/<short>/. ~/diagri-server/` | roll back (step 6, server) |
| S7 | only if `pyproject.toml` or `constraints-tested.txt` changed between `<previous>` and `<sha>`: `~/diagri-server/.venv/bin/python -m pip install -c ~/diagri-server/constraints-tested.txt -e "$HOME/diagri-server[agents]"` (the server runs the model roles on the Anthropic SDK, the `agents` extra: "后续启用模型与控制" in `deploy/SPLIT-DEPLOYMENT.zh-CN.md`; the Pi's P5 has no extra) | roll back (step 6, server, with its `pip install`) |
| S8 | `date '+%Y-%m-%d %H:%M:%S'`: the time it prints is `<started>` | (cannot fail in practice) |
| S9 | `systemctl --user start diagri` | roll back (step 6, server) |

Checks, 1 to 4 on the server and 5 on the Pi; re-run them for up to five minutes while the service comes up (do not sleep in Bash; read the terminal again):

1. `systemctl --user status diagri --no-pager` shows `active (running)`.
2. `journalctl --user -u diagri --since "<started>" --no-pager | grep -c Traceback` prints `0`.
3. `curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:<port>/workbench` prints `200`, with `<port>` the `port` read from `~/.config/diagri-server/config.toml` in step 1 (not a port from the charter: the loopback listener serves only `port`).
4. `journalctl --user -u diagri --since "<started>" --no-pager | grep "Edge connected" | tail -n 3` shows a line `Edge connected: protocol <n>`, with `<n>` the `EDGE_PROTOCOL` value of `<sha>`. `Edge connected: protocol 1, no edge pump-off guard` means the Pi still runs old code: go back to step 4.
5. On the Pi, `grep -n "^EDGE_PROTOCOL" ~/diagri-edge/src/growbridge/remote_ble.py` prints the same line as for `<sha>` (the step 4 check), also when the Pi was not part of this deploy.

Any check still failing after five minutes: roll back (step 6).

## 6. Roll back

The rollback target is the version `DEPLOYED_FROM.txt` named before this deploy (`<previous>`, `<pi-previous>`); its exact files are in `~/diagri-rollback/<stamp>/`.

Server:

```sh
systemctl --user stop diagri
mv ~/diagri-server/src ~/diagri-releases/<short>-failed-src
mv ~/diagri-rollback/<stamp>/src ~/diagri-server/src
cp -a ~/diagri-rollback/<stamp>/pyproject.toml ~/diagri-rollback/<stamp>/constraints-tested.txt ~/diagri-server/
systemctl --user start diagri
```

Pi (if it was changed): the same three file moves with `~/diagri-edge`, no service. Re-run `pip install` as in steps 4 and 5 if the dependency files differ. If `~/diagri-rollback/<stamp>/` is missing, pack `<previous>` (or `<pi-previous>`) with step 3 and install it as in steps 4 and 5. Then run the checks of step 5 again.

Code-only rollback keeps the database. It is not enough once the new code has written data the old code cannot read (automatic jobs, or job records `not_run`: see "回滚服务器"). Restoring `~/diagri-predeploy-<stamp>` then loses everything recorded since the deploy: ask the owner first, in plain Chinese, and do it only on their "可以" in this session.

After a rollback, tell the owner in plain Chinese what happened and that the greenhouse runs the earlier version again. For each task: `python3 scripts/team_record.py set-state <T> blocked --note "deploy of <short> rolled back: <failed check>" --shift <shift id>`.

## 7. Record

On success, append one line to the deploy record on the server (append only; never rewrite earlier lines):

```sh
printf '%s\n' '<YYYY-MM-DD HH:MM> server <sha> pi <sha | unchanged <pi-previous>> previous-server <previous> tasks <T-NNNN ...>' >> ~/diagri-server/DEPLOYED_FROM.txt
```

Then, for each task: `python3 scripts/team_record.py set-state <T> deployed --note "deployed <short> on <server, Pi>" --shift <shift id>`. Leave `~/diagri-releases/`, `~/diagri-rollback/<stamp>/` and `~/diagri-predeploy-<stamp>` in place and name them in the report. Tell the owner in plain Chinese that it is done and what to look at.

## 8. Fold the changelog

Only after a successful deploy, never after a rollback. You do not edit the changelog yourself: the fold is a task, and goes to `main` only through its pull request.

1. List what shipped (read-only, on the Mac): the fragments are `git -C <main> ls-tree --name-only <sha> changelog.d/` without `changelog.d/README.md`; the PR of each is the `#<N>` in `git -C <main> log --first-parent --diff-filter=A --format=%s <sha> -- <fragment>` (`Merge pull request #<N> from ...`). Also note the §1 PRs that change behaviour but have no fragment.
2. Create the task: `python3 scripts/team_record.py new-task --title "Fold the changelog for the <YYYY-MM-DD> deploy" --state ready --claims CHANGELOG.md [--claims changelog.d/<branch-slug>.md ...] --area docs --branch docs/changelog-<YYYY-MM-DD> --why "Deploy of <short> on <YYYY-MM-DD>" --done-when "CHANGELOG.md has a <YYYY-MM-DD> section for <short> and the shipped fragments are deleted" --shift <shift id>`, with one `--claims` per shipped fragment from item 1, named in full (when no fragment shipped, it claims only `CHANGELOG.md`); never claim the whole `changelog.d` folder, which would overlap every active task's own fragment claim. Handle it through SKILL.md step 5 (`check-claims`, dispatch `team-implementer` with `isolation` `"worktree"`). Its brief lists `<sha>`, `<short>`, the deploy date, the shipped fragments with their PR numbers, the PRs without a fragment, and the rules below. The PR is reviewed and merged like any other; it changes nothing that runs.
3. What the developer does, in one commit `docs: changelog for the <YYYY-MM-DD> deploy`: add `## <YYYY-MM-DD>` right under **Unreleased**, with a line naming `<short>`. Move into it the **Unreleased** bullets whose PR is an ancestor of `<sha>`, and each shipped fragment's bullets under the same group (`### Added`, `### Changed`, `### Fixed`), each ending with ` ([#<N>](https://github.com/kirinhcl/diagri/pull/<N>))`; a listed PR without a fragment gets a bullet written the same way. At the first fold, the Unreleased intro sentence ("Merged after the 2026-12-08 deploy ...", reworded to say what this deploy shipped) and the two summary lines (`Documentation:` and `Not listed one by one`) move into the dated section with the rest, and **Unreleased** keeps only the pointer to `changelog.d/`. `git rm` the shipped fragments in the same commit; fragments merged after `<sha>` stay.
