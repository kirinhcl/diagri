# 人按过暂停的阶段不再自己恢复；系统的暂停被杀也不丢（设计）

**日期：** 2026-12-28 · **状态：** 团队设计（T-0343、T-0344） · **分支：** `fix/person-pause-holds`（从 `origin/main` 59edeec4 开）

**前提：** 在 `2026-12-28-orders-survive-a-kill-design.md`（T-0337，分支 `fix/orders-survive-a-kill`，下称“命令表”）合并之后开发。分两个 PR：第一个是人的暂停（T-0343，第 3 节），第二个是系统的暂停（T-0344，第 4 节）。只有第二个用到命令表。

## 1. 为什么

断线、读数过期或重启造成的暂停，条件稳定后会自己结束。人在这时要求暂停，系统回答“已暂停”，却什么都没记下，几分钟后阶段照样恢复并写设备。页面在已暂停时也没有暂停按钮，只能用“人工接管”代替。另一个空隙：告警或规则的暂停要等人处理，但它在交接闸门上等待时进程被杀，重启后就只剩“因重启暂停”，阶段会自己恢复。

## 2. 实测

草稿脚本，真实运行时加模拟设备，Python 3.14。“等待时被杀”是在命令停在闸门上时复制数据目录，再用副本启动，走 15 分钟。

**人的命令，不需要被杀：**

| 情况 | 现在 | 原型 |
| --- | --- | --- |
| 因断线暂停，人再按暂停 | 答“已暂停”，然后**自己恢复**，重新开灯 | 停住 |
| 因重启暂停，人按暂停，再重启一次 | **自己恢复** | 停住 |
| 运行中按暂停，等待时断线暂停先存下 | 答 409，然后**自己恢复** | 停住，记下人的暂停 |
| 同上，按的是停止或接管 | 答 409，然后**自己恢复** | 停止或接管成功 |

**系统的暂停：**

| 情况 | 现在 | 原型 |
| --- | --- | --- |
| 运行中，`alert_pause`、`rule_pause`、`external_change`、`result_unknown`、`clock_anomaly`、`pump_off_unconfirmed`、`transport_unconfirmed` 等待时被杀 | 七种都**自己恢复** | 停住 |
| 真实的告警规则等待时被杀，重启后条件已消失 | **自己恢复**，告警不再报 | 停住 |
| 同上，条件还在，规则时长短于自动恢复的稳定时间 | 再报一次，停住 | 停住 |
| 同上，条件还在，规则时长更长 | **先自己恢复** | 停住 |
| 不被杀：告警暂停等待时，断线暂停先存下 | 告警暂停无声丢掉，**自己恢复** | 停住 |

第一行的事件由脚本直接报告，设备本身是正常的；真实的水泵联锁还会在控制账本里另外拦一道。

**其他“已经是这个状态就直接返回”的命令：** 恢复和开始（已在运行）、接管（已是人工）没有这个空隙，因为运行和人工都不会自己变成人不要的状态。停止和中止对已结束的阶段是拒绝，不是假装成功。换运行单和现场核对在暂停时会留下一行历史，本来就会挡住自动恢复。

## 3. 第一个 PR：人的暂停

### 记在阶段历史里，不记在命令表里

暂停已暂停的阶段没有写入权要交，也不用等，所以这个命令当场就做完了。它是一行真实的历史：`paused → paused`，事件 `pause`，带操作员和原因。现有的 `auto_resume_reason` 看最后一行进入“暂停”的历史，看到 `pause` 就不自动恢复，跨重启也一样。

命令表只记“没做完的命令”。写进去，重启后页面会说这个暂停没做完，那是错的。命令表的设计不把未做完的命令写成历史行，理由是会干扰自动恢复的判断；这里正是要改变那个判断，两者不冲突。

### 规则

- `pause_stage` 遇到已暂停的阶段：若这次暂停按历史有可能自己结束，就存这一行；否则（人已按过、告警、规则、已到最长等待等）照旧直接返回，不加行。“有可能”由 `auto_resume.py` 的新函数 `may_end_by_itself(history)` 判断，还在等关泵证据的暂停也算。
- 存不下就失败：工作流库被锁时答 503，不能答“已暂停”。
- 不改 `paused_at`：最长等待照旧从最初暂停时算，到时仍按运行单的 `on_expiry`。
- 正在路上的自动恢复或人的恢复，会因为阶段已变而被拒绝，暂停优先。
- **被系统抢先时重试。** 命令因 `stage_changed_concurrently` 被拒，重新读取阶段：
  - 暂停：阶段已是“暂停”就重新走一遍 `pause_stage`。
  - 停止、接管：阶段已是“暂停”，而且这次暂停可能自己结束，才重新走一遍。被另一个人的暂停抢先时仍是 409，现有测试 `test_a_pause_that_overtakes_a_take_over_keeps_care` 不变。
  - 重试放在命令表的 `given` 之外，让每次尝试管自己的行；两次之间没有等待。只有命令下达时阶段还没暂停才重试，所以最多一次；对已暂停的阶段下的命令被抢先时，照旧是 409。

### 什么会解除

| 动作 | 结果 |
| --- | --- |
| 人按恢复 | 回到运行中；设备与运行单的差异照旧改回并记录，因为原因仍是断线（`pause_cause` 跳过这一行）。以后新的断线暂停照常自动恢复 |
| 接管、停止、中止 | 阶段离开“暂停”，照现在的规则走；交回等于人恢复 |
| 重启、断线、设备恢复可达 | **不解除** |
| 再按一次暂停 | 答 200，阶段“已暂停”，不加新行；第一次的操作员和原因保留 |

### 页面

- `GET /wb/stages/{id}` 对操作员多一个字段 `resumes_by_itself`：暂停时为真或假，其他状态为空。为真的条件是：假定关泵证据到了，`auto_resume_reason_for` 会给出理由。用的是同一道判断，所以被丢弃或还在内存里的暂停信号、没做完的命令、已结束的轮次都使它为假。模型角色得到的回答不变。
- 状态栏在暂停时多一行。真：“怎样恢复：条件满足时自动恢复，或由人恢复” / “Resumes: by itself if the conditions are met, or when a person resumes it”。假：“怎样恢复：等人恢复” / “Resumes: when a person resumes it”。
- 字段为真时，控制区第一个是“保持暂停” / “Keep paused”，说明“这次暂停可能会自己结束。按下后，阶段一直停到有人恢复它。” / “This pause may end by itself. Press this and the stage stays paused until a person resumes it.”，原因可选。它用同一个暂停接口。按过后按钮消失。
- 历史里这一行（`paused → paused` 的 `pause`）写“操作员让阶段保持暂停” / “An operator kept the stage paused”。
- `auto_resume_pending` 的处理办法改为“如果要让它保持暂停，请在阶段页点‘保持暂停’。” / “To keep it paused, use ‘Keep paused’ on the stage page.” 按下后这条告警最多 30 秒内关闭（下一次自动检查）。

### 告警和浇水

- 人让它保持暂停之后，不发 `stage_waiting`，与人按的普通暂停一样；重启后会发，也与现在一样。`waiting_stages()` 每项多一个 `held`，`stage_alerts` 看它；没有这个键当作假。
- 原来就要等人的暂停，它的 `stage_waiting` 不会被一次按键关掉。按历史就要等人的（例如告警）不加行。按历史可能自己结束、但另有原因挡住的（被丢弃或还在内存里的暂停信号、没做完的命令、已结束的轮次）照样加行，因为重启后要靠它，但 `held` 为假，告警保留；按下之后才出现这样的原因时也会告警。
- `paused_by_operator` 把这一行算作人的暂停：错过的自动浇水记为“操作员暂停了阶段或接管了它”。

## 4. 第二个 PR：系统的暂停

命令表能管住它，加三点，不改表的结构：

1. **记下。** `_take` 处理要等人的事件（`PAUSE_KINDS` 和 `UNCONFIRMED_KINDS`，去掉会自动恢复的 `disconnect_affects` 和 `readings_stale`），且计划里有写入权要交时，在第一次等待之前用 `given` 记一行：命令是事件名，操作员写固定的 `system`。记之前先 `_require_writable()`：锁着就和现在一样抛出，由 `late_interventions` 接住。记不下只写日志。
2. **做完就删。** 与人的命令不同，成功时必须在保存事件的同一个事务里删掉自己的行。原型漏了这一步时，正常的 `pump_off_unconfirmed` 有了关泵证据也不再自动恢复，10 个现有测试失败。被取消时留下，被拒绝或出错时删，都与命令表一致。
3. **被抢先时再看一次。** 这类事件因 `state` 被拒，就按新状态重新处理同一个事件：阶段已暂停，便照现有规则记为 `dropped`，它本来就会挡住自动恢复；`pump_off_unconfirmed` 等则从“暂停”进入恢复核对。其他事件照旧忽略。断线和读数过期不能这样做，否则两个可自动恢复的暂停会互相挡住。

重启后离开恢复核对的历史行，`unfinished_order` 会是事件名；页面显示“没有做完的暂停：告警触发了暂停”这类文字，用已有的 `history.event.*`。阶段等人，`stage_waiting` 自动出现。被杀的 `pump_off_unconfirmed` 即使后来有关泵证据也等人，偏安全。

`report`、`_take`、`_drop`、`_plan_event` 和事件集合已在第一个 PR 里原样移到 `workflow/service_events.py`（否则 `service.py` 超过 800 行），原来的导入名保留。

## 5. 会改的文件（开发的认领）

**第一个 PR（T-0343）**

- `src/growbridge/workflow/auto_resume.py`、`src/growbridge/workflow/service.py`、`src/growbridge/workflow/service_events.py`（新，只搬移）
- `src/growbridge/runtime_alerts.py`、`src/growbridge/workbench/api.py`
- `src/growbridge/web/workbench/` 的 `stage-rules.js`、`pages/stage-actions.js`、`pages/stage.js`、`pages/stage-history.js`
- `src/growbridge/web/workbench/i18n/` 的 `stages.en.js`、`stages.zh.js`、`messages.en.js`、`messages.zh.js`
- `tests/workflow/test_workflow_person_pause.py`（新）、`tests/workflow/test_workflow_auto_resume.py`、`tests/workflow/test_workflow_locked.py`、`tests/e2e/test_e2e_person_pause.py`（新）、`tests/observer/test_alert_scope.py`、`tests/test_auto_irrigation.py`、`tests/workbench/test_workbench_reads.py`、`tests/web/` 的 `stage-rules`、`stage-page`、`stage-status`、`stage-history` 测试
- `docs/wiki/en/` 和 `docs/wiki/zh-CN/` 的 `Workflow-and-State-Machines.md`、`Troubleshooting-Runbook.md`、`Run-a-Research-Round.md`、`API-Reference.md`
- `changelog.d/fix-person-pause-holds.md`（新）

**第二个 PR（T-0344，另开分支）**

- `src/growbridge/workflow/service_events.py`、`src/growbridge/workflow/service.py`、`src/growbridge/workflow/stage_orders.py`
- `src/growbridge/web/workbench/pages/stage-history.js`，`i18n/` 的 `codes.en.js`、`codes.zh.js`
- `tests/workflow/test_stage_orders.py`、`tests/workflow/test_workflow_events.py`、`tests/workflow/test_workflow_service_size.py`、`tests/e2e/test_e2e_orders_survive_a_kill.py`、`tests/web/stage-history.test.mjs`、`tests/web/fixtures/known-codes.json`
- 两种语言的 `Workflow-and-State-Machines.md`、`Control-and-Safety-Model.md`、`Denial-Codes-and-Events.md`、`Troubleshooting-Runbook.md`、`Code-Structure-and-Extension-Points.md`
- `changelog.d/` 里以分支命名的一个文件（新）

## 6. 测试（先写，全部用模拟设备）

**第一个 PR**

1. 端到端：第 2 节第一张表的每一行，走过稳定时间和开灯时间，阶段停住，没有写灯；因读数过期和等关泵证据的暂停也各一例。
2. 解除：人恢复成功，差异改回并记录；下一次断线暂停照常自动恢复；接管、停止、中止都成功。
3. 按三次只有一行；对人的暂停、告警暂停、`right_lost`、已到最长等待的暂停不加行，告警暂停的 `stage_waiting` 仍开着。
4. 库被锁时答 503 且没有新行。
5. 自动恢复和人的恢复正在读设备时按下暂停：恢复被拒，阶段停住。
6. 抢先：接管在交回一个权之后被系统暂停抢先，重试成功，养护权没有留下失效的；被另一个人抢先仍是 409。
7. 最长等待从最初的暂停算；`on_expiry = "stop"` 仍会停止。
8. 页面：字段为真才有按钮；两种语言的文字；模型角色的回答没有新字段，模型角色按暂停仍被拒绝。

**第二个 PR**

1. 七种事件等待时被杀，重启后停住，`unfinished_order` 正确；断线和读数过期被杀后仍会自动恢复。
2. 真实告警规则，条件消失和条件还在各一例；停服务时取消这个等待，行留下。
3. 正常做完时表是空的；有关泵证据的恢复照常（现有测试不改）。
4. 两种顺序的抢先；断线与读数过期互相抢先时仍会自动恢复。
5. 记录失败（锁、磁盘满）时，暂停的结果与现在相同，锁着时事件仍留在内存。

原型（命令表用一个最小的替身）上，工作流全部测试和自动恢复、写入权对账、锁的运行时测试通过（1170 个）。更早一版原型另跑了端到端、工作台、观察者和执行器测试，12 个失败来自上面第 2 点（10 个）、停止和接管重试过宽（1 个）和一个缺少方法的测试替身（1 个），都已改正；改正后没有再整套重跑。三个检查导入路径的测试文件在草稿环境里不能跑。页面部分没有做原型。

设计不依赖 asyncio 的时序。抢先的测试用占住闸门和事件来定顺序，不用等待时间；3.11 由 CI 跑，开发时在本地 3.11 上另跑一次抢先和取消的测试。

## 7. 安全审查要看的

- 新的历史行和命令表的行都只能阻止自动恢复：不发权、不触发写入、不碰关泵和保护。
- 没有一条路径在没存下时答“已暂停”。
- 重试只做人刚下的那个收回写入权的命令，不会重试恢复、开始或交回。
- 模型角色仍不能暂停、恢复或停止阶段，也看不到新字段。

## 8. 不包括

- 恢复核对中按暂停：仍明确拒绝（409）。离开核对后，页面会给出“保持暂停”。
- 解除“保持暂停”而回到自动恢复：没有这个选项，人直接按恢复。
- 只在内存里等锁的事件，又恰好被杀：仍会丢，与现在一样。
- 交接时出了别的错误的告警暂停：照旧由运行时报错，不重试。

## 9. 决定

1. 人暂停一个可能自己恢复的阶段，记成一行 `paused → paused` 的 `pause` 历史，从此只有人能恢复；重启不解除。
2. 这一行必须存下才算成功；按历史原来就要等人的暂停不加行。
3. 最长等待仍从最初的暂停算；人恢复时仍按断线的规则改回差异。
4. 暂停、停止、接管被系统的暂停抢先时自动重试；停止和接管被另一个人抢先时仍拒绝。
5. 阶段页显示暂停会不会自己结束；会的时候才有“保持暂停”。
6. 人让它保持暂停后不再发 `stage_waiting`，直到重启；另有原因挡住自动恢复的，告警保留。
7. 要等人的系统暂停，在第一次等待之前记进命令表，做完在同一事务里删；断线和读数过期不记。
8. 要等人的系统事件被抢先时，按新状态再处理一次，不再无声丢掉。
9. 分两个 PR，第二个先移出事件代码。
