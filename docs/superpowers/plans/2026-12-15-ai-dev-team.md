# AI 开发团队实施计划

> **以代码和 spec 为准：** 本计划和已合入的代码或 spec 不一致时，以代码和 spec 为准（命令行拆在 `scripts/team_record_cli.py`，`team_record.py` 只转交；新增终态 `done`；总账仓库用 `record` 分支；Agent 工具没有 `run_in_background` 参数）。

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让组长按班次自己跑起来：一份私有团队总账和操作它的脚本，四个角色定义，一份班次流程 skill，一个拦截危险 git 操作的 hook，每天三班的定时任务。

**Architecture:** 确定性的部分写成代码：`scripts/team_record.py`（只用标准库）负责总账的读写、状态转换、校验、划定冲突、看板、锁和对账清单；`scripts/team_guard.py` 是 Bash 的 PreToolUse hook。需要判断的部分写成提示：`.claude/agents/team-*.md` 四个角色、`.claude/skills/team-shift/` 班次流程、项目 `CLAUDE.md`。总账本身不进公开仓库，放在 `<主检出>/.local/team/`，用它自己的 git 推到私有仓库 `kirinhcl/diagri-team`。

**Tech Stack:** Python ≥ 3.11 标准库（`tomllib`、`argparse`、`dataclasses`、`subprocess`、`json`），pytest，ruff；git、gh；Claude Code 子代理、skill、hooks、桌面应用定时任务。

**Spec:** `docs/superpowers/specs/2026-12-15-ai-dev-team-design.md`

## Global Constraints

- `scripts/team_record.py`、`scripts/team_guard.py` 只用标准库；CI 的 Python 3.11、3.13 和本机 3.14 都能跑。
- ruff：line-length 100，target py311；`ruff check --no-cache src tests scripts` 和 `ruff format --check --no-cache src tests scripts` 必须通过。
- 进公开仓库的文件不写密钥、密码、设备地址（IP、主机名）、个人邮箱、个人数据或带用户名的绝对路径（`/Users/...`）。私有的路径和主机写在 `charter.md`。
- 总账根目录默认是 `<主检出>/.local/team`：取 `git rev-parse --path-format=absolute --git-common-dir` 的父目录。在任何 worktree 里运行都指向同一处。
- 状态集合与转换只按 Task 1 的表，别处不另定义。
- 限额（spec §8）：每天 08:00、13:00、18:00 各一班；同时最多 3 个开发代理；单班最长 4 小时，锁的失效时间也是 4 小时；5 小时或每周额度窗口到 90% 不再派新活；在制品（designing/building/in-review）上限 5；审查 2 轮；连续 3 班无进展要重新规划；给负责人的消息每天最多一条。
- 团队从不 `gh pr merge --admin`，从不推送到 `main`；删除有未合并提交的分支前先存 `refs/backup/team/<branch>`；从不 `git worktree remove --force`。
- 给负责人的文字一律中文大白话；仓库里的代码、提交信息、PR 用英文，遵守约定式提交，提交末尾带 `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`。
- 测试放 `tests/team/`，文件名都以 `test_team_` 开头（tests 下没有 `__init__.py`，文件名必须全局唯一）。
- worktree 里跑测试：`PYTHONPATH=src "$(git rev-parse --path-format=absolute --git-common-dir)/../.venv/bin/pytest" tests/team -q`，不用 xdist。

## Review Focus

1. 定时班和负责人说的"开工"同时开始：只有一个拿到锁，另一个留言后停止；超过 4 小时的锁可以接管。（Task 3：`test_team_lock_held_by_other_session_refuses`、`test_team_stale_lock_is_taken_over`）
2. 划定路径写法不一：`src/growbridge/workflow` 与 `./src/growbridge/workflow/service.py`、结尾有没有斜杠，都要判为重叠；`src/growbridge/work` 与 `src/growbridge/workflow/` 不重叠。（Task 2：`test_team_claims_overlap`）
3. 分支的 PR 已经合并（squash，或合并后又加了提交），但分支上仍有 `main` 没有的提交：清单里要带上 PR 状态 `MERGED`，不能当成新的孤儿分支去"做完"。（Task 4：`test_team_branch_with_merged_pr_reports_merged_state`）
4. 拦截 hook 遇到复合命令和变体：`cd x && git push origin main`、`git push -u origin HEAD:refs/heads/main`、`gh pr merge 61 --merge --admin` 要拦；`git push origin feat/main-menu`、`git commit -m "push to main later"` 要放行。（Task 6：`test_team_guard_cases`）
5. 有人手改坏了任务文件（TOML 写错、状态拼错）：`validate` 报出文件名和问题；其他命令抛 `RecordError`、退出码 1，不能静默跳过。（Task 1：`test_team_validate_reports_bad_toml_with_file_name`、`test_team_load_tasks_raises_on_bad_file`）

---

### Task 1: 总账的数据模型、状态转换与校验

**Files:**
- Create: `scripts/team_record.py`
- Create: `tests/team/conftest.py`
- Test: `tests/team/test_team_record_model.py`

**Interfaces:**
- Produces（`scripts/team_record.py`）：
  - `STATES: tuple[str, ...] = ("idea", "ready", "designing", "building", "in-review", "merged", "awaiting-deploy", "deployed", "done", "blocked", "dropped")`（`done`：只改总账、不改仓库的活做完了，2026-12-15 加）
  - `ACTIVE_STATES: frozenset[str] = frozenset({"designing", "building", "in-review"})`
  - `TRANSITIONS: dict[str, frozenset[str]]`（下表）
  - `class RecordError(Exception)`：消息里写明文件名和问题
  - `@dataclass(frozen=True) class Task`：`id: str, title: str, state: str, created: str, updated: str, depends_on: tuple[str, ...], claims: tuple[str, ...], area: tuple[str, ...], branch: str, worktree: str, pr: int, decisions: tuple[str, ...], body: str, path: Path`
  - `@dataclass(frozen=True) class Decision`：`id: str, title: str, date: str, area: tuple[str, ...], source: str, supersedes: str, superseded_by: str, body: str, path: Path`
  - `parse_task(path: Path) -> Task`、`parse_decision(path: Path) -> Decision`
  - `render_task(task: Task) -> str`、`render_decision(decision: Decision) -> str`
  - `load_tasks(root: Path) -> list[Task]`（按 id 排序）、`load_decisions(root: Path) -> list[Decision]`
  - `next_id(existing: Iterable[str], prefix: str) -> str`
  - `transition(task: Task, new_state: str, note: str, shift: str, today: str) -> Task`
  - `validate(root: Path) -> list[str]`
- Produces（`tests/team/conftest.py`）：fixture `rec`（用 `importlib.util.spec_from_file_location` 加载 `scripts/team_record.py`，做法同 `tests/test_claude_code_client.py` 第 11–26 行）；fixture `make_task`，返回工厂 `make_task(root: Path, **fields) -> Task`，没给的字段用合法默认值（`state="ready"`、日期 `"2026-12-15"`、空元组、`pr=0`、`path=root / "tasks" / f"{id}.md"`）。

任务文件格式（所有任务共用，照这个写）：

```text
+++
id = "T-0007"
title = "Light-dark alert"
state = "in-review"
created = "2026-12-15"
updated = "2026-12-15"
depends_on = []
claims = ["src/growbridge/observer/"]
area = ["observer"]
branch = "feat/light-dark-alert"
worktree = ""
pr = 0
decisions = []
+++

## 为什么
……

## 做完的标准
……

## 历史
- 2026-12-15 [2026-12-15-0800] created as in-review
```

决定文件的字段顺序是 `id, title, date, area, source, supersedes, superseded_by`，正文四节：`## 背景`、`## 决定`、`## 理由`、`## 错了的代价`。

状态转换表：

| 从 | 可以到 |
| --- | --- |
| idea | ready, dropped |
| ready | designing, building, done, blocked, dropped |
| designing | ready, building, done, blocked, dropped |
| building | in-review, done, blocked, dropped |
| in-review | building, merged, blocked, dropped |
| merged | awaiting-deploy |
| awaiting-deploy | deployed, blocked |
| blocked | ready, designing, building, in-review, awaiting-deploy, dropped |
| deployed, done, dropped | （无） |

- [ ] **Step 1: 写失败的测试** `tests/team/test_team_record_model.py`

```python
def test_team_round_trip_keeps_every_field(rec, make_task, tmp_path):
    task = make_task(tmp_path, id="T-0007", claims=("src/growbridge/observer/",), pr=61)
    task.path.parent.mkdir(parents=True, exist_ok=True)
    task.path.write_text(rec.render_task(task), encoding="utf-8")
    assert rec.parse_task(task.path) == task

def test_team_next_id_pads_and_continues_after_the_highest(rec):
    assert rec.next_id([], "T") == "T-0001"
    assert rec.next_id(["T-0001", "T-0009"], "T") == "T-0010"

def test_team_transition_returns_new_task_and_appends_history(rec, make_task, tmp_path):
    old = make_task(tmp_path, state="building")
    new = rec.transition(old, "in-review", "PR #70 opened", "2026-12-16-0800", "2026-12-16")
    assert (old.state, new.state, new.updated) == ("building", "in-review", "2026-12-16")
    assert "- 2026-12-16 [2026-12-16-0800] building → in-review: PR #70 opened" in new.body

def test_team_illegal_transition_raises(rec, make_task, tmp_path):
    with pytest.raises(rec.RecordError, match="deployed → building"):
        rec.transition(make_task(tmp_path, state="deployed"), "building", "x", "s", "2026-12-16")

def test_team_validate_reports_bad_toml_with_file_name(rec, tmp_path):
    (tmp_path / "tasks").mkdir()
    (tmp_path / "decisions").mkdir()
    (tmp_path / "tasks" / "T-0001-bad.md").write_text('+++\nid = "T-0001\n+++\n')
    assert any("T-0001-bad.md" in p for p in rec.validate(tmp_path))

def test_team_validate_flags_state_refs_and_unclaimed_active_task(rec, make_task, tmp_path):
    # 写入三个任务：state="doing"；depends_on=("T-0099",) 且 decisions=("D-0005",)；
    # state="building" 且 claims=()
    problems = "\n".join(rec.validate(tmp_path))
    for expected in ("unknown state 'doing'", "T-0099", "D-0005", "no claims"):
        assert expected in problems

def test_team_load_tasks_raises_on_bad_file(rec, tmp_path):
    (tmp_path / "tasks").mkdir()
    (tmp_path / "tasks" / "T-0001-bad.md").write_text("no frontmatter")
    with pytest.raises(rec.RecordError, match="T-0001-bad.md"):
        rec.load_tasks(tmp_path)
```

- [ ] **Step 2: 运行，确认失败**（`scripts/team_record.py` 不存在）

Run: `PYTHONPATH=src "$(git rev-parse --path-format=absolute --git-common-dir)/../.venv/bin/pytest" tests/team -q`
Expected: 全部 ERROR/FAIL

- [ ] **Step 3: 实现上面 Interfaces 里的名字**

frontmatter 是两行 `+++` 之间的 TOML，用 `tomllib.loads` 解析；`render_*` 按格式里的字段顺序写，字符串用 `json.dumps(s, ensure_ascii=False)`（合法的 TOML 基本字符串），列表写成单行数组。`transition` 把历史行追加到 `## 历史` 下（没有这一节就补上）。`validate` 还要检查：id 唯一；文件名以自己的 id 开头；in-review 的任务 `pr > 0` 或有 `branch`；`superseded_by` 指向存在的决定。所有函数返回新对象，不改旧对象。

- [ ] **Step 4: 运行，确认通过；跑 ruff**

Run: 同 Step 2；`ruff check --no-cache scripts/team_record.py tests/team` 和 `ruff format --check --no-cache scripts/team_record.py tests/team`
Expected: 7 passed；ruff 无输出

- [ ] **Step 5: 提交**

```bash
git add scripts/team_record.py tests/team/conftest.py tests/team/test_team_record_model.py
git commit -m "feat: team record model with states and validation"
```

### Task 2: 划定冲突、相关决定、看板

**Files:**
- Modify: `scripts/team_record.py`
- Test: `tests/team/test_team_record_claims.py`

**Interfaces:**
- Consumes: Task 1 的 `Task`、`Decision`、`ACTIVE_STATES`、`STATES`
- Produces:
  - `normalize_claim(path: str) -> str`：去掉开头的 `./`、合并 `//`、去掉结尾的 `/`
  - `claims_overlap(a: str, b: str) -> bool`：规范化后相等，或一方是另一方加 `/` 的前缀
  - `conflicting_tasks(task: Task, others: Iterable[Task]) -> list[tuple[str, str, str]]`：`(对方 id, 我的路径, 对方的路径)`，两个路径都是规范化后的；只看 `ACTIVE_STATES` 里、id 不同的任务
  - `decisions_for(task: Task, decisions: Iterable[Decision]) -> list[Decision]`：至少共享一个 `area`，且 `superseded_by == ""`
  - `render_board(tasks: Sequence[Task], decisions: Sequence[Decision], today: str) -> str`：第一行 `# 看板（{today} 生成，勿手改）`；按 `STATES` 顺序每个状态一节，行格式 `- T-0001 标题`，有 PR 时加 ` (PR #61)`；最后一节 `## 决定（按领域）`，只列没被取代的决定

- [ ] **Step 1: 写失败的测试**

```python
@pytest.mark.parametrize(("a", "b", "expected"), [
    ("src/growbridge/workflow", "./src/growbridge/workflow/service.py", True),
    ("src/growbridge/workflow/", "src/growbridge/workflow", True),
    ("src/growbridge/work", "src/growbridge/workflow/", False),
    ("docs/wiki/en/API-Reference.md", "docs/wiki/en/API-Reference.md", True),
    ("docs/wiki/en/", "docs/wiki/zh-CN/API-Reference.md", False),
])
def test_team_claims_overlap(rec, a, b, expected):
    assert rec.claims_overlap(a, b) is expected

def test_team_conflicts_only_with_active_tasks(rec, make_task, tmp_path):
    me = make_task(tmp_path, id="T-0003", state="ready", claims=("src/growbridge/runtime.py",))
    busy = make_task(tmp_path, id="T-0001", state="building", claims=("src/growbridge/",))
    done = make_task(tmp_path, id="T-0002", state="merged", claims=("src/growbridge/runtime.py",))
    assert rec.conflicting_tasks(me, [me, busy, done]) == [
        ("T-0001", "src/growbridge/runtime.py", "src/growbridge")
    ]

def test_team_decisions_for_skips_superseded_and_other_areas(rec, make_task, tmp_path): ...
    # D-0001 area=("workflow",) 被 D-0002 取代；D-0002 area=("workflow",)；D-0003 area=("web",)
    # 任务 area=("workflow",) → 只返回 D-0002

def test_team_board_lists_states_in_order(rec, make_task, tmp_path):
    board = rec.render_board([...ready 的 T-0002, building 的 T-0001 (pr=61)], [], "2026-12-16")
    assert board.startswith("# 看板（2026-12-16 生成，勿手改）")
    assert board.index("T-0002") < board.index("T-0001 ")   # ready 一节在 building 之前
    assert "(PR #61)" in board
```

- [ ] **Step 2: 运行，确认失败**（名字未定义）
- [ ] **Step 3: 实现上面五个函数**
- [ ] **Step 4: 运行 `tests/team`，确认全部通过；跑 ruff**
- [ ] **Step 5: 提交** `feat: team record claims, related decisions and board`

### Task 3: 根目录、初始化、收件箱、锁

**Files:**
- Modify: `scripts/team_record.py`
- Test: `tests/team/test_team_record_lock.py`

**Interfaces:**
- Produces:
  - `default_root(cwd: Path) -> Path`：`git -C cwd rev-parse --path-format=absolute --git-common-dir` 的父目录 `/ ".local" / "team"`；不是 git 仓库时抛 `RecordError`
  - `init_record(root: Path) -> list[Path]`：缺什么建什么：`tasks/`、`decisions/`、`shifts/`，以及各带一行中文标题的 `charter.md`、`inbox.md`、`asks.md`、`board.md`；返回新建的路径；从不覆盖
  - `append_wish(root: Path, text: str, today: str) -> None`：在 `inbox.md` 末尾追加 `- {today} 「{text}」`，原话不改
  - `acquire_lock(root: Path, session: str, now: datetime, max_hours: float = 4.0) -> bool`：锁文件 `shift.lock`，内容 `{"session": ..., "started": ISO 8601}`；不存在时用 `os.open(..., O_CREAT | O_EXCL)` 新建；已存在且超过 `max_hours`，或就是同一个 session，则改写并返回 True；否则 False
  - `release_lock(root: Path, session: str) -> None`：只删自己的锁，别人的锁抛 `RecordError`

- [ ] **Step 1: 写失败的测试**

```python
def test_team_default_root_from_worktree_points_to_main_checkout(rec, tmp_path):
    # 在 tmp_path/repo 里 git init、提交一次、git worktree add ../wt
    assert rec.default_root(tmp_path / "wt") == (tmp_path / "repo" / ".local" / "team").resolve()

def test_team_init_is_idempotent_and_never_overwrites(rec, tmp_path):
    rec.init_record(tmp_path)
    (tmp_path / "charter.md").write_text("负责人自己的规矩", encoding="utf-8")
    assert rec.init_record(tmp_path) == []
    assert (tmp_path / "charter.md").read_text(encoding="utf-8") == "负责人自己的规矩"

def test_team_append_wish_keeps_owner_words(rec, tmp_path):
    rec.init_record(tmp_path)
    rec.append_wish(tmp_path, "想让 DiAGRI 每天早上发一份温室小结", "2026-12-16")
    inbox = (tmp_path / "inbox.md").read_text(encoding="utf-8")
    assert "- 2026-12-16 「想让 DiAGRI 每天早上发一份温室小结」" in inbox

def test_team_lock_held_by_other_session_refuses(rec, tmp_path):
    t0 = datetime(2026, 12, 16, 8, 0, tzinfo=UTC)
    assert rec.acquire_lock(tmp_path, "s1", t0) is True
    assert rec.acquire_lock(tmp_path, "s2", t0 + timedelta(hours=1)) is False

def test_team_stale_lock_is_taken_over(rec, tmp_path):
    t0 = datetime(2026, 12, 16, 8, 0, tzinfo=UTC)
    rec.acquire_lock(tmp_path, "s1", t0)
    assert rec.acquire_lock(tmp_path, "s2", t0 + timedelta(hours=4, minutes=1)) is True
    assert json.loads((tmp_path / "shift.lock").read_text())["session"] == "s2"

def test_team_release_refuses_other_sessions_lock(rec, tmp_path):
    rec.acquire_lock(tmp_path, "s1", datetime(2026, 12, 16, 8, 0, tzinfo=UTC))
    with pytest.raises(rec.RecordError):
        rec.release_lock(tmp_path, "s2")
```

- [ ] **Step 2: 运行，确认失败**
- [ ] **Step 3: 实现上面五个函数**
- [ ] **Step 4: 运行 `tests/team`，确认全部通过；跑 ruff**
- [ ] **Step 5: 提交** `feat: team record root, init, inbox and shift lock`

### Task 4: 对账清单

**Files:**
- Modify: `scripts/team_record.py`
- Test: `tests/team/test_team_record_inventory.py`

**Interfaces:**
- Consumes: `Task`、`RecordError`
- Produces:
  - `Runner = Callable[[list[str], Path], str]`：返回 stdout，失败抛 `RecordError`；默认实现 `run_command(args: list[str], cwd: Path) -> str`（`subprocess.run`，失败转 `RecordError`，消息带命令和 stderr）
  - `@dataclass(frozen=True) class BranchInfo`：`name: str, ahead: int, pr: int, pr_state: str`（没有 PR 时 `0` 和 `""`）
  - `@dataclass(frozen=True) class Inventory`：`unnamed_branches: tuple[BranchInfo, ...], unnamed_worktrees: tuple[str, ...], unnamed_prs: tuple[int, ...], merged_prs: tuple[int, ...]`
  - `take_inventory(repo: Path, tasks: Iterable[Task], run: Runner = run_command) -> Inventory`

它发出的命令（测试里的假 runner 按这几条精确匹配）：
1. `git for-each-ref --format=%(refname:short) refs/heads`
2. `git rev-list --count origin/main..<branch>`（每个非 `main` 分支一次）
3. `git worktree list --porcelain`
4. `gh pr list --state all --limit 1000 --json number,headRefName,state`

规则：`main` 跳过；`ahead > 0` 且没有任务的 `branch` 等于它，就是未点名分支；一个分支有多个 PR 时取编号最大的。第一个 worktree 是主检出，跳过；其余的如果没有任务的 `worktree`（解析后）等于它，就是未点名。状态 `OPEN` 且没有任务的 `pr` 等于它的 PR 是未点名。`merged_prs` 是处于 `in-review`、而 GitHub 报 `MERGED` 的任务的 PR 编号。

- [ ] **Step 1: 写失败的测试**

```python
def test_team_orphan_branch_worktree_and_open_pr_are_listed(rec, tmp_path): ...
    # 假数据：分支 main、feat/light-dark-alert(ahead 3, 无 PR)；worktree 主检出 + wt-a；
    # PR 37 OPEN 分支 fix/demo-recorder；没有任务
    inv = rec.take_inventory(repo, [], fake_run)
    assert rec.BranchInfo("feat/light-dark-alert", 3, 0, "") in inv.unnamed_branches
    assert str(wt_a) in inv.unnamed_worktrees and inv.unnamed_prs == (37,)

def test_team_branch_with_merged_pr_reports_merged_state(rec, tmp_path):
    # 分支 feat/manual-device-panel ahead 2，PR 43 MERGED
    assert rec.BranchInfo("feat/manual-device-panel", 2, 43, "MERGED") in inv.unnamed_branches

def test_team_named_items_are_not_listed(rec, make_task, tmp_path): ...
    # 任务 branch="feat/light-dark-alert"、worktree=<wt-a>、pr=37 → 三个元组都为空

def test_team_in_review_task_whose_pr_merged_is_reported(rec, make_task, tmp_path): ...
    # 任务 state="in-review", pr=59；PR 59 MERGED → inv.merged_prs == (59,)

def test_team_runner_failure_raises_record_error(rec, tmp_path):
    def failing(args, cwd):
        raise rec.RecordError("gh: not logged in")
    with pytest.raises(rec.RecordError, match="not logged in"):
        rec.take_inventory(tmp_path, [], failing)
```

- [ ] **Step 2: 运行，确认失败**
- [ ] **Step 3: 实现 `run_command`、`BranchInfo`、`Inventory`、`take_inventory`**
- [ ] **Step 4: 运行 `tests/team`，确认全部通过；跑 ruff**
- [ ] **Step 5: 提交** `feat: team record inventory of branches, worktrees and PRs`

### Task 5: 命令行

**Files:**
- Modify: `scripts/team_record.py`
- Test: `tests/team/test_team_record_cli.py`

**Interfaces:**
- Consumes: Task 1–4 的全部函数
- Produces: `build_parser() -> argparse.ArgumentParser`、`main(argv: list[str] | None = None) -> int`；`if __name__ == "__main__": raise SystemExit(main())`

全局参数放在子命令前：`--root`（默认 `default_root(Path.cwd())`）、`--today`（默认今天，测试用）。退出码：0 成功；1 发现问题或 `RecordError`（消息打到 stderr）；2 用法错误（argparse）；3 锁被占。

| 子命令 | 参数 | 做什么 |
| --- | --- | --- |
| `init` | | `init_record`，打印新建的路径 |
| `wish TEXT` | | `append_wish` |
| `new-task` | `--title`（必填）`--state`（默认 `idea`）`--why` `--done-when` `--claims*` `--area*` `--branch` `--worktree` `--pr` `--shift` | 新文件 `tasks/{id}-{slug}.md`（slug：标题里的 ASCII 字母数字转小写、用 `-` 连接、最长 40 字符；没有就只用 `{id}.md`）；正文含 `## 为什么`、`## 做完的标准`、`## 历史`（首行 `created as {state}`）；打印 id |
| `set-state ID STATE` | `--note`（必填）`--shift`（必填） | `transition` 后写回；非法转换退出 1 |
| `update ID` | `--claims*` `--area*` `--branch` `--worktree` `--pr` `--decisions*` `--depends-on*` `--note` `--shift` | 只改给出的字段，更新 `updated`，写一行历史 |
| `check-claims ID` | | 打印冲突；有冲突退出 1 |
| `new-decision` | `--title`（必填）`--area*` `--source`（必填）`--supersedes` | 新文件 `decisions/{id}-{slug}.md`；有 `--supersedes` 时给旧决定写 `superseded_by`（旧决定只改这一个字段）；打印 id |
| `decisions-for ID` | | 每行 `D-0003 标题` |
| `board` | | 写 `board.md` |
| `validate` | | 每行一个问题；有问题退出 1 |
| `lock acquire` / `lock release` | `--session`（必填）`--max-hours`（默认 4） | 被占退出 3 |
| `inventory` | `--repo`（默认 `--root` 往上两级的主检出） | 把 `Inventory` 打印成 JSON |

- [ ] **Step 1: 写失败的测试**

```python
def test_team_cli_new_task_then_set_state(rec, tmp_path, capsys):
    base = ["--root", str(tmp_path), "--today", "2026-12-16"]
    assert rec.main([*base, "init"]) == 0
    assert rec.main([*base, "new-task", "--title", "Light-dark alert", "--state", "ready",
                     "--claims", "src/growbridge/observer/"]) == 0
    assert capsys.readouterr().out.strip().endswith("T-0001")
    assert (tmp_path / "tasks" / "T-0001-light-dark-alert.md").exists()
    assert rec.main([*base, "set-state", "T-0001", "building", "--note", "go", "--shift", "s"]) == 0
    assert rec.load_tasks(tmp_path)[0].state == "building"

def test_team_cli_exit_codes(rec, tmp_path): ...
    # check-claims 有冲突 → 1；validate 有问题 → 1；lock 被别人占 → 3；未知任务 T-0042 → 1

def test_team_cli_new_decision_supersedes_marks_old(rec, tmp_path): ...
    # 先建 D-0001，再 new-decision --supersedes D-0001 → D-0001 的 superseded_by == "D-0002"
```

- [ ] **Step 2: 运行，确认失败**
- [ ] **Step 3: 实现 `build_parser` 和 `main`**
- [ ] **Step 4: 运行 `tests/team`，确认全部通过；跑 ruff；`python3 scripts/team_record.py --root <临时目录> --help` 能列出全部子命令**
- [ ] **Step 5: 提交** `feat: team record command line`

### Task 6: 拦截 hook

**Files:**
- Create: `scripts/team_guard.py`
- Create: `.claude/settings.json`
- Modify: `tests/team/conftest.py`（加 fixture `guard`，用同样的 importlib 方式加载 `scripts/team_guard.py`）
- Test: `tests/team/test_team_guard.py`

**Interfaces:**
- Produces:
  - `blocked_reason(command: str, *, current_branch: Callable[[], str], ref_exists: Callable[[str], bool]) -> str | None`
  - `main(stdin: TextIO = sys.stdin) -> int`：读 hook 的 JSON（`tool_name`、`tool_input.command`、`cwd`）；不是 Bash 返回 0；被拦时把原因写到 stderr、返回 2；否则 0。JSON 读不了或内部出错一律返回 0（hook 的 bug 不能卡死所有会话）。`current_branch` 和 `ref_exists` 的真实实现在 `cwd` 里跑 `git`。

拦截规则（复合命令先按 `&&`、`||`、`;`、`|`、换行切开，再逐段 `shlex.split`；`shlex` 失败的段放行）：

| 情形 | 原因（照抄） |
| --- | --- |
| `gh pr merge` 带 `--admin` | `团队不用管理员绕过合并；等 CI 全绿后用普通合并。` |
| `git push` 的某个位置参数等于 `main`，或以 `:main`、`:refs/heads/main` 结尾；或没有 refspec 且 `current_branch() == "main"` | `团队不直接推送到 main；改动走 PR。` |
| `git branch -D X`、`git branch --delete --force X`、`git push R --delete X`、`git push R :X`，且 `ref_exists("refs/backup/team/X")` 为假 | `删分支前先存备份：git update-ref refs/backup/team/X X` |
| `git worktree remove` 带 `--force` 或 `-f` | `不强删 worktree；先确认里面没有未提交的改动。` |

`.claude/settings.json` 的内容（照抄）：

```json
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Bash",
        "hooks": [
          {
            "type": "command",
            "command": "[ ! -f \"$CLAUDE_PROJECT_DIR/scripts/team_guard.py\" ] || python3 \"$CLAUDE_PROJECT_DIR/scripts/team_guard.py\""
          }
        ]
      }
    ]
  }
}
```

（`[ ! -f … ] ||` 这一段是为了让还没有这个脚本的旧 worktree 不被 `python3` 找不到文件时的退出码 2 误拦。）

- [ ] **Step 1: 写失败的测试**

```python
@pytest.mark.parametrize(("command", "blocked"), [
    ("cd x && git push origin main", True),
    ("git push -u origin HEAD:refs/heads/main", True),
    ("gh pr merge 61 --merge --admin", True),
    ("git push origin feat/main-menu", False),
    ('git commit -m "push to main later"', False),
    ("gh pr merge 61 --merge --delete-branch", False),
    ("git worktree remove --force .claude/worktrees/x", True),
    ("git worktree remove .claude/worktrees/x", False),
])
def test_team_guard_cases(guard, command, blocked):
    reason = guard.blocked_reason(command, current_branch=lambda: "feat/x", ref_exists=lambda r: False)
    assert (reason is not None) is blocked

def test_team_guard_bare_push_on_main_is_blocked(guard):
    assert guard.blocked_reason("git push", current_branch=lambda: "main", ref_exists=lambda r: False)

def test_team_guard_branch_delete_needs_backup(guard):
    cmd = "git branch -D feat/light-dark-alert"
    assert guard.blocked_reason(cmd, current_branch=lambda: "main", ref_exists=lambda r: False)
    assert guard.blocked_reason(cmd, current_branch=lambda: "main", ref_exists=lambda r: True) is None

def test_team_guard_main_exit_codes(guard, capsys):
    payload = {"tool_name": "Bash", "tool_input": {"command": "gh pr merge 1 --admin"}, "cwd": "."}
    assert guard.main(io.StringIO(json.dumps(payload))) == 2
    assert "管理员" in capsys.readouterr().err
    assert guard.main(io.StringIO(json.dumps({"tool_name": "Read", "tool_input": {}}))) == 0
    assert guard.main(io.StringIO("not json")) == 0
```

- [ ] **Step 2: 运行，确认失败**
- [ ] **Step 3: 实现 `blocked_reason` 和 `main`，写 `.claude/settings.json`**
- [ ] **Step 4: 运行 `tests/team`，确认全部通过；跑 ruff；在 worktree 里 `echo '{"tool_name":"Bash","tool_input":{"command":"git push origin main"},"cwd":"."}' | python3 scripts/team_guard.py; echo $?` 输出原因和 `2`**
- [ ] **Step 5: 提交** `feat: guard hook blocks admin merges, pushes to main and unbacked deletions`

### Task 7: 角色、班次流程、项目 CLAUDE.md

**Files:**
- Create: `.claude/agents/team-designer.md`、`.claude/agents/team-implementer.md`、`.claude/agents/team-reviewer.md`、`.claude/agents/team-safety-reviewer.md`
- Create: `.claude/skills/team-shift/SKILL.md`、`.claude/skills/team-shift/deploy.md`、`.claude/skills/team-shift/migration.md`
- Create: `CLAUDE.md`
- Test: `tests/team/test_team_files.py`

**Interfaces:**
- Consumes: Task 5 的子命令（文中写命令时子命令紧跟 `scripts/team_record.py`，全局参数不写在前面）；Task 6 的拦截规则
- Produces: 子代理类型名 `team-designer`、`team-implementer`、`team-reviewer`、`team-safety-reviewer`；skill 名 `team-shift`

每个文件必须包含的决定（措辞自定）：

- **四个角色的 frontmatter**：`name`（等于文件名去掉 `.md`）、`description`、`tools`。`team-reviewer`、`team-safety-reviewer`：`Read, Grep, Glob, Bash`（不能改代码）。`team-implementer`：`Read, Edit, Write, Bash, Grep, Glob`。`team-designer`：`Read, Write, Edit, Grep, Glob, Bash`。
- **四个角色的正文都写**：spec C5、C8、C9 的规矩；只在派活说明给的 worktree 和划定路径里工作，要碰划定外的文件就停下来报告；最终报告固定三节：`## 做了什么`、`## 决定`（每条：决定、理由、错了的代价、领域）、`## 没做完或存疑`。
- **team-implementer**：先写测试；提交、推送自己的分支；用 `gh pr create` 开 PR（英文标题和正文、测试计划、结尾 `🤖 Generated with [Claude Code](https://claude.com/claude-code)`）；从不合并、从不部署。
- **team-reviewer**：输入是 PR 编号、任务文件、引用的决定；检查 `gh pr diff N --name-only` 都在划定路径内、CONTRIBUTING 清单、有测试、安全底线、没有密钥/IP/个人数据；结论第一行是 `APPROVE` 或 `REQUEST_CHANGES`，后面是编号的意见；不往 GitHub 发评论，结论只交给组长。
- **team-safety-reviewer**：按 `docs/wiki/en/Control-and-Safety-Model.md` 逐条核对改动；结论格式同上。
- **team-designer**：spec 写到 `docs/superpowers/specs/YYYY-MM-DD-<topic>-design.md`，中文，抬头格式同现有 spec（`**日期：** … · **状态：** … · **分支：** …`）；提交到任务的分支。
- **SKILL.md**：frontmatter `name: team-shift`，`description` 写"运行 DiAGRI 开发团队的一班（组长）。负责人说'开工'或定时班启动时使用。"。正文按 spec §7 第 1–9 步，每步写出确切命令：
  - 班次 id 格式 `YYYY-MM-DD-HHMM`，也用作锁的 session；任何提前收班的路径都要 `lock release`。
  - 额度：用 ToolSearch 加载 `mcp__ccd_session_mgmt__get_usage`；任一窗口 ≥ 90% 不派新活；用完就写简短报告收班。
  - 对账：`inventory` 的每一项都建任务或更新任务；`merged_prs` 里的任务转 `merged`（需要部署的再转 `awaiting-deploy`）。
  - 派活：先 `check-claims`、`decisions-for`；用 Agent 工具，`subagent_type` 是角色名，开发代理 `isolation: "worktree"`、`run_in_background: true`，同时最多 3 个；派活说明列出任务文件全文、相关决定、划定路径、做完标准。
  - 审查：改动路径落在 `src/growbridge/control/`、`src/growbridge/executor/`、`src/growbridge/workflow/` 下时，再派 `team-safety-reviewer`；两轮不过转 `blocked`。
  - 合并：`gh pr checks N` 四项全过、审查通过的仍是最终 diff，才 `gh pr merge N --merge --delete-branch`；一次一个；被应用安全检查拦下的操作记进报告的 `## 等开工重做`，等负责人下次"开工"重做；无人值守的班次照常派活，但从不自己重做被拦下的操作。唯一的例外是代理 worktree 被拒（EnterWorktree 需要人批准）：不手工建 worktree，也不不加隔离地派活，`set-state <T> blocked`，本班可经第 4 步 (c) 再试一次；第二次仍被拒就留在 `blocked`，写进 `## 等开工重做`（`<T>: dispatch <subagent_type> with isolation "worktree"`）；被拒的修改轮把编号的审查意见简短写进 `blocked` 说明和那一条，重试或重做时放进派活说明。
  - 给负责人：只限 spec §4 三类；中文大白话、附建议答案；先看 `asks.md` 今天是否已经发过，发过就只写进报告；用 ToolSearch 找 `PushNotification`，有就推送。负责人在会话里回答时，原话和日期记进 `asks.md`。
  - 收班：`board`、`validate`（有问题写进报告）、报告写到 `shifts/<班次 id>.md`（开头是给负责人的中文摘要：做完了什么 / 等你的 / 下一步）、`git -C <root> add -A && git -C <root> commit`、`git -C <root> push`、`lock release`。
  - 负责人说"开工"且 `asks.md` 里有等部署的事：按 `deploy.md` 走。
- **deploy.md**：前提是负责人**在本会话里**、在组长说明要部署什么之后说了"可以"，`asks.md` 里的记录不算；连接走 Terminal 面板（`mcp__terminal__run_in_terminal`），因为 Bash 连不到；主机和用户从 `charter.md` 的 `## 部署连接` 读，不写进仓库；出现密码提示而没有团队密钥时，请负责人在 Terminal 面板里自己输入并等待，代理从不输入；顺序和检查照 `deploy/SPLIT-DEPLOYMENT.zh-CN.md` 的升级一节（先树莓派后服务器，核对 `EDGE_PROTOCOL`、`systemctl --user status diagri`、日志里的 `Edge connected`）；退回用服务器 `DEPLOYED_FROM.txt` 里上一版；成功后更新 `DEPLOYED_FROM.txt`，任务转 `deployed`。
- **migration.md**：spec §11 的四步；删分支或 worktree 前先 `git update-ref refs/backup/team/<b> <b>`；来源（side-session notes、`.local/handover/`、本项目的自动记忆、PR 里没勾的测试计划项）的确切路径从 `charter.md` 的 `## 私有路径` 读；来源只读；每条仍有效的裁决用 `new-decision --source <来源路径>` 记下。
- **CLAUDE.md**（英文为主，引用的中文原样保留）：总账在 `<主检出>/.local/team/`，存在时就是在做的活和决定的权威来源；改某一块之前先 `decisions-for`；不是班次的会话要改本仓库代码时，先 `new-task` 并 `check-claims`；负责人说出对 DiAGRI 的想法时用 `wish` 原样记下；负责人说"开工"就按 `.claude/skills/team-shift/SKILL.md` 跑一班；CONTRIBUTING 的规矩和安全底线；给负责人的话用中文大白话，不把技术选择交给负责人。

- [ ] **Step 1: 写失败的测试** `tests/team/test_team_files.py`

```python
REPO = Path(__file__).resolve().parents[2]
TEAM_FILES = [*sorted((REPO / ".claude/agents").glob("team-*.md")),
              *sorted((REPO / ".claude/skills/team-shift").glob("*.md")), REPO / "CLAUDE.md"]

def test_team_agent_files_have_matching_names_and_descriptions(): ...
    # 正好四个文件；frontmatter 的 name == 文件名去掉 .md；description 非空

def test_team_reviewers_cannot_edit(): ...
    # team-reviewer、team-safety-reviewer 的 tools 里没有 Edit、Write

def test_team_every_record_command_in_instructions_exists(rec): ...
    # 在 TEAM_FILES 里找 r"team_record\.py\s+([a-z][a-z-]*)"；每个都在 build_parser() 的子命令里，
    # 且至少找到 init、inventory、check-claims、lock、board、validate

def test_team_files_hold_no_addresses(): ...
    # TEAM_FILES + spec：没有 IPv4；除 noreply@anthropic.com 外没有邮箱；没有 "/Users/"

def test_team_settings_hook_guards_missing_script():
    settings = json.loads((REPO / ".claude/settings.json").read_text())
    command = settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert command.startswith("[ ! -f") and "scripts/team_guard.py" in command
```

- [ ] **Step 2: 运行，确认失败**
- [ ] **Step 3: 写八个文件**
- [ ] **Step 4: 运行 `tests/team`，确认全部通过；跑 ruff**
- [ ] **Step 5: 提交** `feat: team roles, shift procedure and project instructions`

### Task 8: 合并进 main

**Files:** 无新文件

- [ ] **Step 1: 改分支名** `git branch -m docs/ai-dev-team-design feat/ai-dev-team`
- [ ] **Step 2: 全量检查**：`ruff check --no-cache src tests scripts`、`ruff format --check --no-cache src tests scripts`、`PYTHONPATH=src "$(git rev-parse --path-format=absolute --git-common-dir)/../.venv/bin/pytest" -q`。Expected：ruff 无输出，pytest 全过。
- [ ] **Step 3: 整支分支的独立审查**：派一个全新的 code-reviewer 子代理看 `git diff origin/main...HEAD`（给它 spec 和本计划的路径）；CRITICAL、HIGH 全修，修完再跑 Step 2。
- [ ] **Step 4: 推送并开 PR**：`git push -u origin feat/ai-dev-team`；`gh pr create`，标题 `feat: AI development team (lead shifts, team record, guard hook)`，正文写摘要、spec 和计划路径、测试计划、结尾归属行。
- [ ] **Step 5: 等 CI**：用应用的 PR 工具（`mcp__ccd_pr__get_status` / `bind_pr`）看四个 CI 任务；全绿后 `gh pr merge <N> --merge --delete-branch`（负责人 2026-12-15 已同意合并不再问）。
- [ ] **Step 6: 快进主检出**：主检出干净时 `git -C <主检出> pull --ff-only`；不干净就停下，在报告里写明，不 stash。

### Task 9: 建总账（私有）

在主检出里做，Task 8 合并之后。

- [ ] **Step 1:** `python3 scripts/team_record.py init` → 打印新建的路径
- [ ] **Step 2:** `git -C .local/team init -b record`（总账仓库的分支叫 `record`，拦截 hook 的 main 规则不会碰到它）；`git -C .local/team remote add origin <kirinhcl/diagri-team 的 SSH 地址>`
- [ ] **Step 3: 写 `charter.md`**，标题依次是：`## 负责人的三种联系时机`（spec §4 三条和消息规则，附原问"只在这三种时候找你、合并也不再问你，可以吗？"、原答"可以，写设计"，2026-12-15）；`## 额度`（原话"额度用完了就暂停呗，不用给我留额度"，2026-12-15；90% 收尾线，写成组长读的格式 `- Usage: 90%（2026-12-15，「额度用完了就暂停呗，不用给我留额度」）`）；`## 合并规则`（spec §7 第 7 步）；`## 安全底线`（spec §2 反目标）；`## 限额与时间表`（spec §8 的数字，每个一行，格式同上：`- <What>: <value>（日期，「原话」）`，`<What>` 用 `.claude/skills/team-shift/SKILL.md` "Fixed values" 表的行名，比如 `- Working agents: 3（…）`；组长每班读这些行，它们覆盖表里的默认值）；`## 划定规则`（spec §7 第 5 步和 C7 热点文件清单）；`## 部署连接`（本机的服务器别名和 Pi 别名（SSH 别名，团队密钥 2026-12-15 已装好，Pi 经服务器），以及 Terminal 面板怎么用它们连；别名只写在这里，不进仓库）；`## 私有路径`（side-session notes 文件夹、本项目自动记忆文件夹、`.local/handover/` 的绝对路径）；`## 规矩只能由负责人放宽`。
- [ ] **Step 4: 放进迁移任务**：`python3 scripts/team_record.py new-task --title "Migrate ledgers and rulings into the record" --state ready --area team --why "设计第 11 节第 2、3 步" --done-when "每条未完成的后续事项都成了任务或有理由的放弃；每条仍有效的裁决都成了决定并链接来源"`
- [ ] **Step 5:** `python3 scripts/team_record.py validate` → 无输出、退出 0；`python3 scripts/team_record.py board`
- [ ] **Step 6:** `git -C .local/team add -A && git -C .local/team commit -m "chore: start the team record"`；`git -C .local/team push -u origin record`；核对 `git -C .local/team ls-remote origin record` 的哈希等于 `git -C .local/team rev-parse HEAD`

### Task 10: 定时班与第一班

- [ ] **Step 1: 建定时任务**（`mcp__scheduled-tasks__create_scheduled_task`）：`taskId` `diagri-team-shift`，`title` `DiAGRI 团队班次`，`cronExpression` `0 8,13,18 * * *`，不指定 `model`。`prompt` 自成一体：说明这是 DiAGRI 开发团队的定时班；先 `cd` 到主检出的绝对路径；读 `.claude/skills/team-shift/SKILL.md` 并严格照做；无人值守，不部署，不向负责人提技术问题。
- [ ] **Step 2: 立刻跑一次**（`mcp__scheduled-tasks__run_scheduled_task`），等它结束。
- [ ] **Step 3: 核对第一班**：`shifts/` 下有这班的报告；`shift.lock` 已不存在；`python3 scripts/team_record.py inventory` 里三个"未点名"列表都为空；`validate` 无问题；`git -C .local/team ls-remote origin record` 等于本地 HEAD。哪一项不满足，就修 skill 或脚本（走 PR），再跑一次。
- [ ] **Step 4: 用中文大白话告诉负责人**：团队开始干活了、每天几点开班、第一班做了什么、以后会在什么时候找负责人。

### Task 11（仅当负责人同意）：团队专用 SSH 密钥

- [ ] **Step 1:** 生成一把团队专用密钥（ed25519），放在负责人的 SSH 文件夹里，权限 600。
- [ ] **Step 2:** 请负责人在 Terminal 面板里把公钥装到服务器和树莓派（各输一次自己的密码；代理只把命令准备好，不输入密码）；服务器上 `authorized_keys` 的那一行加 `from="<Mac 的 ZeroTier 地址>"` 限制。
- [ ] **Step 3:** 在 `charter.md` 的 `## 部署连接` 写明用这把密钥的连接方式；用它跑一次只读命令（`systemctl --user status diagri`）确认不再要密码。
