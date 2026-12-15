# Deploy (attended shifts only)

Part of the `team-shift` skill, step 8. A deploy restarts the service that runs the owner's experiments, so it happens only here, in a session the owner is in. The upgrade order and checks follow "升级到边缘协议 2" and "回滚服务器" in `deploy/SPLIT-DEPLOYMENT.zh-CN.md`.

## 0. When you may deploy

All of these must hold, or you do not deploy:

1. The owner is in this session: they said "开工" here, or answered the deploy question here. A scheduled (unattended) shift never deploys.
2. You told them, in one plain-Chinese message, what will change in the greenhouse or on the workbench, which machines (the server, the Pi or both), that the service restarts (a short gap in recording), and how it goes back (to the version running now).
3. After that message, the owner replied "可以" in this session. A "可以" in `asks.md`, in another session or in the scheduled prompt does not count.

Then, in `asks.md`, move the deploy question to `## 已答` with their words and the date.

### The first team deploy

This method has not yet run on the real machines. If no task has reached `deployed` yet (`grep -l '^state = "deployed"' <root>/tasks/*.md` prints nothing), this is the first team deploy, and three more rules hold:

1. Before step 3, show the owner the exact steps you will run, in plain Chinese, one line each (for example "在服务器上先停下服务，把现在的数据整个复制一份"). Their "可以" in step 0 must come after that list.
2. Keep every backup and rollback step below (the data copy and the `~/diagri-rollback/<stamp>` copy in steps 4 and 5, step 6 ready to run). Skip none of them.
3. Mark a task `deployed` (step 7) only after every check in step 5 has passed: `EDGE_PROTOCOL` on the Pi, `systemctl --user status diagri`, `Edge connected` in the journal, and the workbench answering HTTP 200.

## 1. Connect and read what runs now

- The Bash tool cannot reach the server or the Pi: they are on a private network. Run every command on them through the Terminal panel: load `mcp__terminal__run_in_terminal` and `mcp__terminal__read_terminal` with ToolSearch, run a command with the first, read its output with the second (`wait_for_output_ms` for slow commands).
- `## 部署连接` in `<root>/charter.md` names the SSH aliases this Mac uses (today `diagri-server` for the server and `diagri-pi` for the Pi, which is reached through the server) and the workbench port. Below, `<server>` and `<pi>` stand for those aliases. Use only the aliases: never write a machine's address, its real host name or a user name into the repository, a commit or a PR.
- The team's SSH key lets `ssh <server>` and `ssh <pi>` connect without a password. Check it first in the Terminal panel: `ssh <server> 'systemctl --user is-active diagri'` and `ssh <pi> 'true'`. Run the "on the server" and "on the Pi" commands below either inside an `ssh <server>` (or `ssh <pi>`) session in a Terminal tab, or one at a time as `ssh <server> '<command>'`.
- Fallback, only when the key fails and a password prompt appears: write to the owner "终端里在要登录密码，请你在 Terminal 面板里自己输入，输完告诉我。", then wait (read the terminal again with `wait_for_output_ms`) and go on in that open connection. Never type a password or put one in a command, even when asked. The key does not replace the owner's "可以": step 0 still holds.
- On the server: `cat ~/diagri-server/DEPLOYED_FROM.txt`. The commit it names last for the server is `<previous>`; the one for the Pi is `<pi-previous>`. These are the rollback targets: write both into the shift report before you change anything.
- On the Mac (Bash): `git -C <main> fetch origin`; `<sha>` is `git -C <main> rev-parse origin/main` and `<short>` is `git -C <main> rev-parse --short origin/main`. Every task in `awaiting-deploy` must be in it: `git -C <main> merge-base --is-ancestor $(gh pr view <N> --json mergeCommit --jq .mergeCommit.oid) <sha>` exits 0 for each task's PR `<N>`.
- If `git -C <main> cat-file -e <previous>^{commit}` (or the same for `<pi-previous>`) fails, the running version is not a commit you know: stop. Tell the owner in plain Chinese that the deploy is paused and why, and write it in the report.

## 2. Which machines

- The Pi runs `growbridge.remote_ble`, which loads `transport.py` and `protocol.py`. The Pi is in this deploy only if this prints something:

  ```sh
  git -C <main> diff --name-only <pi-previous> <sha> -- src/growbridge/remote_ble.py src/growbridge/transport.py src/growbridge/protocol.py pyproject.toml constraints-tested.txt
  ```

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

Below, `<stamp>` is `date +%Y%m%d-%H%M` taken once, written literally.

## 4. The Pi (only if it is in the deploy)

On the Pi:

```sh
mkdir -p ~/diagri-rollback/<stamp>
mv ~/diagri-edge/src ~/diagri-rollback/<stamp>/src
cp -a ~/diagri-edge/pyproject.toml ~/diagri-edge/constraints-tested.txt ~/diagri-rollback/<stamp>/
cp -a ~/diagri-releases/<short>/. ~/diagri-edge/
```

If `pyproject.toml` or `constraints-tested.txt` changed between `<pi-previous>` and `<sha>`, also run `~/diagri-edge/.venv/bin/python -m pip install -c ~/diagri-edge/constraints-tested.txt -e ~/diagri-edge`.

Check: `grep -n "^EDGE_PROTOCOL" ~/diagri-edge/src/growbridge/remote_ble.py` on the Pi prints the same line as `git -C <main> show <sha>:src/growbridge/remote_ble.py | grep -n "^EDGE_PROTOCOL"` on the Mac. The Pi has no service of its own: the server's next connection starts the new code.

## 5. The server

On the server (the data backup is the one "回滚服务器" asks for; the scheduled backups in `~/diagri-backups/` cannot replace it):

```sh
systemctl --user stop diagri
cp -a ~/.local/share/diagri-server ~/diagri-predeploy-<stamp>
mkdir -p ~/diagri-rollback/<stamp>
mv ~/diagri-server/src ~/diagri-rollback/<stamp>/src
cp -a ~/diagri-server/pyproject.toml ~/diagri-server/constraints-tested.txt ~/diagri-rollback/<stamp>/
cp -a ~/diagri-releases/<short>/. ~/diagri-server/
date '+%Y-%m-%d %H:%M:%S'
systemctl --user start diagri
```

If `pyproject.toml` or `constraints-tested.txt` changed between `<previous>` and `<sha>`, run `~/diagri-server/.venv/bin/python -m pip install -c ~/diagri-server/constraints-tested.txt -e ~/diagri-server` before `start`. The time printed just before `start` is `<started>`.

Checks, 1 to 4 on the server and 5 on the Pi; re-run them for up to five minutes while the service comes up (do not sleep in Bash; read the terminal again):

1. `systemctl --user status diagri --no-pager` shows `active (running)`.
2. `journalctl --user -u diagri --since "<started>" --no-pager | grep -c Traceback` prints `0`.
3. `curl -fsS -o /dev/null -w '%{http_code}\n' http://localhost:<port>/workbench` prints `200` (`<port>` from `## 部署连接`).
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
