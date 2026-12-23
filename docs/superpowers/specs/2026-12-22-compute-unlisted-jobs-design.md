# 集群列表里查不到的计算任务（设计）

**日期：** 2026-12-22 · **状态：** 团队设计（T-0202、T-0203） · **分支：** `fix/compute-unlisted-jobs`（从 `origin/main` e924be03 开）

## 为什么

FirecREST 的任务列表会不会列出已结束的任务，文档没有写。现在的代码却把“按名字查不到”当成失败：
`reconcile` 立即把尝试记为 `failed`，并删掉它在集群上的目录，可能删掉一个已经算完的结果。反过来，
结果已经算完、只等取回时，`fetch` 和 `cleanup` 又先去列表里按编号查名字，查不到就取不回，而名字
（`gb-<尝试编号>`）服务本来就知道。另外，没人来取的 `fetching` 尝试从不提示；取回成功后若清理失败，
尝试留在 `fetching`，也没有任何记录。

## “查不到”说明什么

**查不到从来不是失败的证据。** 刚提交还没列出、早已结束被移出列表、列表不完整、换了账号，看上去都是
同一个空列表。

| 情况 | 证明了什么 | 怎么处理 |
|---|---|---|
| 提交在最后一步之前被拒（`SubmitRejected`） | 没有运行 | 同现在：`failed`，不计费 |
| 列表给出终止状态 | 已结束 | 同现在 |
| 列表可读，但没有这个任务 | 什么也没有 | 保持未结，记 `outcome_unknown` |
| 调用失败、超时、答复读不懂、重名 | 什么也没有 | 保持未结，记 `backend_error` |

## 用户看到的变化

**1. 查不到的尝试留在原处，不自动结算，也不删文件。**

- 没有任务编号的（`prepared`、`reconcile`）：转为或留在 `reconcile`。有编号的（`queued`、`running`）：
  阶段不变。两者都记 `outcome_unknown`，tick 继续按原间隔再查；任务重新出现就照常接上。
- 预留的机时和存储**继续占着**，不转成已用。对额度的占用与现在“按整笔计费”相同，但不会先记一笔可能
  不对的账。只有操作员结算时才按整笔预留计费。
- 立刻出现在 `GET /wb/compute` 的 `stuck` 和收件箱里。

**2. 避免同一份工作算两遍。** `retry` 只接受 `failed`，未结的尝试自然不能重试。另外，若同一任务下
已有处于 `reconcile` 的尝试，且模板、模板版本、参数、输入全都相同，新的提交或重试以 `state` 拒绝
（新原因 `attempt_unresolved`，参数为那次尝试的编号）。检查放在 `_reserve` 的事务里。只看 `reconcile`：
正常排队或运行中的相同任务不受影响。

**3. 谁能删目录。** 只有两种情况会删：

- 提交者取回了全部文件、校验通过、并且结果已经**先**写入数据库；
- 操作员在现有的 `POST /wb/compute/attempts/{attempt_id}/settle` 上结算（管理员、近期重新认证、写明
  理由，都不变）。模型角色仍被这个路由拒绝。

结算没有编号的尝试时，先按名字再查一次：查到且未结束就取消，再清理。查询出错记 `cancel_failed`；
查不到不算出错。控制台的确认框加一句：集群上的目录会被删除，包括还没取回的结果。

**4. 剩下的目录看得见，也能再清一次。** `done` 或 `failed` 的尝试只要带 `cleanup_failed` 或
`cancel_failed`，也列入 `stuck`。对它再次调用同一个结算路由，**只重做清理**（`cancel_failed` 时也
重做取消）：阶段、计费、校验值不变；`settled_by` 和 `settle_reason` 只在原来为空时写入，否则理由追加到
`error`。成功后代码改为 `settled_by_operator`，从列表消失；失败则留在列表里。其他已结束的尝试仍以
`state` 拒绝。控制台对这种行把按钮写成“再清理一次”，确认框不提计费。

目录已经不在时，`rm` 可能报错。`cleanup_by_name` 在 `rm` 失败后列一次 `FIRECREST_WORKDIR`：答复是
可读的列表且其中没有这个名字，就算清理完成；其他情况抛出原来的错误。判断错了只会漏报一个目录，不会
多删东西。

**5. 按名字取回。** `fetch` 改收任务名，不再查任务列表。进入 `fetching` 说明列表曾明确报告过
`completed`，所以之后是否还列出无关紧要。

**没有见过 `completed` 的尝试不开放给模型取回**：任务可能还在写，半份输出也能通过校验，随后目录就被
删了。操作员先在集群上查清 `gb-<尝试编号>`，需要的结果手工取走，再结算。

**6. 卡住的 `fetching`。** 每次开始取回时更新一次 `updated_at`。没有错误、又超过
`STUCK_AFTER_SECONDS`（1 小时）没有动静的，列入 `stuck`，新原因 `not_fetched`（`age_seconds`）。
超过 1 小时的大文件传输也会被列出，提示文字要说明这一点。重启后不自动取回：阶段在数据库里，同一项目的
研究员任务用尝试编号再调 `fetch_compute_artifacts` 即可，列出的文件会重新下载并覆盖残留的半个文件。

**7. 取回之后的清理。** 顺序改为：校验 → 写入结果和校验值，同时预先记上 `cleanup_failed`（“清理尚未
确认”）→ 清理 → 成功才清掉错误。清理失败或中途重启都不影响已取回的结果，只留下第 4 点的提示。没有写成
（被并行的取回抢先，或操作员已结算）就不清理；操作员已结算时照旧丢弃本地文件。

**提示文字**（中英两份）：

- `outcome_unknown`：“集群的任务列表里没有这个任务。它可能运行过，也可能还在运行；预留的额度继续占用，
  集群上的文件都保留着。” 下一步：“在集群上查清这个任务，取走需要的结果，再了结它；了结会删除它在集群
  上的目录。”
- `not_fetched`：“结果算完后已有{age_seconds}没有取回。” 下一步：“大文件可能还在传输；否则让研究员按尝试
  编号重新取回，不需要了就了结它。”
- `cleanup_failed`、`cancel_failed` 的下一步改为：“对它再清理一次。”
- `not_refreshed` 的下一步：了结之前先取走需要的结果。

设备不受影响，也没有新的模型权限。不改数据库结构。旧版本已记为 `failed` 的尝试不改写；其中当时清理失败的
会按第 4 点重新出现。

## 实现要点

- `service.py` 现为 797 行。**第一个提交只搬代码**：把 `MAX_TEXT_CHARS`、`_check_text`、`_check_value`、
  `template_problem`、`validate_params`、`_require_amount`、`validate_inputs` 搬到新文件
  `compute/params.py`，跨文件用的 `_require_amount` 改名 `require_amount`，引用处直接改成新路径，不留转发。
  `_settle_unknown` 随后删除。
- `backend.py`：新增 `JobNotListed(BackendError)`；`fetch(job_name, out_dir, max_bytes)`；删除
  `cleanup(job_id)`，只留 `cleanup_by_name`。`FirecrestBackend._job` 找到 0 个时抛 `JobNotListed`，多于
  1 个仍是 `BackendError`。`FakeBackend` 同步，`status` 查不到也抛 `JobNotListed`，并删除 `cleaned`。
- `reconcile` 查不到时用带条件的写入：`_update(id, ("prepared", "reconcile"), unsettled=True,
  phase="reconcile", …)`，输给并发结算时不改任何东西。`tick` 单独捕获 `JobNotListed`；它记录错误的两处
  写入都加 `unsettled=True`，免得覆盖操作员刚留下的清理提示。
- 每次复查都会更新 `updated_at`（保证 `_due` 轮转），所以 `overview` 对 `prepared`、`reconcile` 改用
  `created_at` 计算等待时间和 `since`；这两个阶段带 `outcome_unknown` 时，不论多久都按 `error` 列出。
- 没有新的并发原语或超时，3.11 与 3.14 的差异不影响设计。并发测试用 `FakeBackend.hold` 或替换方法来
  固定先后，不靠真实等待；CI 的 3.11 任务照常运行。

## 与 PR #154 的关系

它也改 `firecrest.py`：文件头“The API reports no CPU…”一段、导入、`SCRIPT_SETS_TIME`、`check_template`、
`_script` 和 `submit`。本改动只碰文件头里 `job_info` 那一条（止于“instead of guessing”，后面不加行）、
`_job`、`fetch`、`cleanup` 和 `cleanup_by_name`；`JobNotListed` 会让 `backend` 的导入列表多一行，不要动
它后面的行。新测试都放新文件；`test_compute_firecrest_backend.py` 只改旧调用，不在第 500–512 行附近加内容。

唯一必然重叠的是两种语言的 Status-and-Known-Limitations 里 “Jobs on CSC” 那一行。把它放进单独的最后一个
提交；谁后合并，谁先并入 `main`，在那一行里保留双方的句子。Configuration-Reference 和 Enable-DiAGRI
不改。

## 预计改动的文件

一个 PR：两项任务改的是同一批函数，拆开只会互相冲突。

- 源码：`src/growbridge/compute/` 下 `params.py`（新）、`service.py`、`backend.py`、`firecrest.py`、
  `overview.py`、`refusals.py`；`src/growbridge/sim/compute.py`、`runtime_compute.py`、`codes.py`、
  `denial_codes.py`；`src/growbridge/workbench/compute.py`（只改说明文字）。
- 控制台：`src/growbridge/web/workbench/pages/compute-attempts.js`；`i18n/` 下 `en.js`、`zh.js`、
  `messages.en.js`、`messages.zh.js`、`denials.en.js`、`denials.zh.js`。
- 新测试：`tests/compute/test_compute_unlisted.py`、`tests/compute/test_compute_fetch_by_name.py`、
  `tests/compute/test_compute_leftovers.py`、`tests/web/compute-cleanup.test.mjs`。
- 要改的旧测试：`tests/compute/` 下 `test_compute_recovery.py`、`test_compute_lifecycle.py`、
  `test_compute_error_codes.py`、`test_compute_outputs.py`、`test_compute_params.py`、
  `test_compute_reasons.py`、`test_compute_firecrest_backend.py`；`tests/workbench/test_workbench_compute.py`；
  `tests/web/fixtures/message-codes.json`、`tests/web/fixtures/compute.json`。
- Wiki（`docs/wiki/en/` 和 `docs/wiki/zh-CN/` 同一提交）：Troubleshooting-Runbook（“A stuck compute
  attempt”）、API-Reference（结算路由那一行）、Denial-Codes-and-Events（`state` 那一行）、
  Status-and-Known-Limitations（见上）。
- `changelog.d/fix-compute-unlisted-jobs.md`。

## 测试计划

先写测试。除注明外都用 `FakeBackend` 和假时钟。

`test_compute_unlisted.py`：

1. 回执丢失且查不到：留在 `reconcile`，预留不变，已用为 0，`cleaned_names` 为空，代码 `outcome_unknown`；
   崩溃留下的 `prepared` 同样。
2. 之后任务重新列出：接上编号，错误清空，`submit` 只调用过一次。
3. 排队或运行中的任务查不到：阶段和预留不变，记 `outcome_unknown`；查询本身失败则记 `backend_error`。
4. 多次 tick 之后仍在 `stuck`，`since` 是提交时间；超过 `TICK_BATCH` 个查不到的尝试不会饿死后面的。
5. 未结时 `retry` 被拒；相同工作再提交得到 `attempt_unresolved` 且没有新预留；参数不同可以提交；操作员
   结算后可以重试。
6. 操作员结算：按整笔计费，目录删除；按名字查到仍在运行的任务会先取消；查询失败记 `cancel_failed`。
7. 查名字的途中操作员结算：迟到的查询不改结算结果。

`test_compute_fetch_by_name.py`（服务层，加 `FirecrestBackend` 配 `fake_firecrest`）：

8. 见过 `COMPLETED` 后任务从列表消失：仍能取回并清理，取回期间没有 `job_info` 调用。
9. 从未见过 `completed` 的尝试不能取回，也不删任何东西。
10. `fetching` 满 1 小时列为 `not_fetched`，刚开始的不列；开始取回会刷新计时。
11. 换一个新的服务实例（模拟重启），输出目录里留有半个文件：再取回得到完整文件和 `done`。
12. 清理时数据库里已经是 `done` 且有校验值；清理失败仍返回文件，留下 `cleanup_failed`；清理中途被取消
    也留下该提示。

`test_compute_leftovers.py`：

13. 清理失败的 `done` 和 `failed` 都列入 `stuck`；再次结算只重做清理，计费、阶段、校验值不变，随后消失；
    再失败则仍列出。没有该提示的已结束尝试仍被拒绝。
14. `rm` 失败：工作目录列表里没有该名字算完成；仍有该名字、列表读不懂或列表失败都抛出错误。

`compute-cleanup.test.mjs`：两种语言的确认框都说明会删目录；已结束的行显示“再清理一次”且不提计费。

`test_workbench_compute.py` 加：模型角色和非管理员不能重做清理。

旧测试中，“查不到就按整笔计费并清理”的断言（recovery、lifecycle、error_codes）改为新行为；按编号的
`fetch`、`cleanup` 调用改为按名字，“清理时按编号查出别人的任务”一条由现有的按名字拒绝测试代替。最后跑
全部测试、`tests/docs/`、控制台测试和 ruff。

## 不包括

- 让操作员在控制台上声明“这个任务其实已完成”，从而开放自动取回。
- 后台自动取回；两个并行的取回共用一个输出目录时的互斥。
- 清理已取消、或失败后没人取回的尝试留下的目录；取消路径上“查不到”的处理和文字。
- 从集群读取真实用量；对真实 CSC 的验证。

## 决定

1. 查不到不是失败的证据；尝试保持未结，由后来的列表或操作员来定。
2. 未结期间预留继续占用；只有操作员结算才按整笔计费。
3. 目录只在“结果已校验并已入库”或操作员结算时删除，模型不能删它没取到的结果。
4. 取回和清理一律按服务自己生成的任务名，不依赖任务列表。
5. 没有见过 `completed` 的任务不自动取回，避免把半份输出当成结果。
6. 未结时拒绝提交完全相同的工作，原因 `attempt_unresolved`。
7. 重做清理沿用结算路由，不加新路由；只对带清理或取消失败代码的已结束尝试开放。
8. 取回结果先入库、后清理，清理失败不推翻成功的取回。
9. `fetching` 1 小时没有动静就提示，由人或研究员接着取，不自动取回。
10. 参数检查搬到 `compute/params.py`；整个改动一个 PR。
