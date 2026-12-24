# 数据集导出写明每个阶段是协议的第几个阶段（设计）

**日期：** 2026-12-24 · **状态：** 团队设计（T-0264） · **分支：** `feat/export-protocol-stage`（从 `origin/main` da33c303 开）

## 1. 为什么

训练数据集的表格只有 `stage_id`，读的人不知道一行数据属于育苗还是开花。数据集用来训练作物基础模型，生长阶段是关键的协变量。工作流已经在提交运行单时存下“这是协议的第几个阶段”（[2026-12-23-stage-place-design.md](2026-12-23-stage-place-design.md)），导出只要把它带出来，不必推算。

## 2. 现在的样子

- 四张样本表和 `interventions.csv` 有 `stage_id`，没有任何表说明它是什么。
- `actions.csv` 连 `stage_id` 也没有，虽然快照里的动作记录有。
- `measurements.csv` 没有 `stage_id`：手工测量的记录里本来就没存。
- 一次导出对应一个快照，一个快照冻结一个阶段的时间窗口。同一轮的几个阶段可以共用一个实验编号。
- 数据集没有结构版本号。`croissant.json` 的 `version` 是快照的版本。

## 3. 改成什么样

### 3.1 新表 `stages.csv`

每个阶段一行，按 `stage_id` 排序，放在 `units.csv` 之后。列的说明用英文，CSV、Croissant 和结果包 README 的列说明都从 `schema.py` 生成。

| 列 | 类型 | 说明（写进 `schema.py`） |
| --- | --- | --- |
| `stage_id` | Text | Identifier of the stage: one run sheet carried out in the round. A stage that was stopped and done again has another identifier. |
| `protocol_stage` | Integer | Place of this stage among the stages of the protocol version the round ran under, counted from 1. No unit. Empty when it was not recorded; it is never estimated. |
| `protocol_stage_name` | Text | Name the protocol gives that place, such as a growth phase, exactly as typed; not a standard term. Empty when the place was not recorded or has no name. |
| `is_snapshot_stage` | Boolean | True for the stage whose time window this snapshot froze; the rows of measurements.csv were taken in that window or in the short grace period after it. Empty in every row when no single stage matches the window. |

表的说明：“Stages the exported rows refer to, and the stage the snapshot froze, with their place in the protocol.”

**为什么是单独一张表。** 样本表有上百万行，每行重复名字会增大文件，而且四处重复。`stage_id` 在新表里不重复，Croissant 的 `references` 可以直接连接。序号和名字都要：序号给出先后，也能区分重名的阶段；名字说明是什么阶段。

### 3.2 哪些行

`stages.csv` 的行 = 导出的样本行、动作行和干预行里出现过的 `stage_id`（空的不算），加上快照所冻结的那个阶段。

- **不列**这个实验的其他阶段。否则冻结之后又交一份运行单，同一快照再导出就会多一行。
- 工作流里找不到的 `stage_id`（例如早期数据）也有一行，序号和名字为空，保证引用总能对上。
- 样本逐条流过时只收集 `stage_id` 的集合，内存不随样本数增长。

**哪个阶段是快照的阶段：** 清单里 `window` 的开始时间与该实验某个阶段的 `started_at` 完全相等，且只有一个相等。结果包现在也用“开始时间完全相等”来挑选快照。没有或多于一个相等时，整列为空，不取最近的一个。

### 3.3 其他表

- `actions.csv` 在**最后**加一列 `stage_id`（Text）：“Stage the request was made for. Empty when none.” 取自该请求最后归档的那条记录，与整行一致。
- 所有 `stage_id` 列都加引用 `stages.csv.stage_id`。样本表和 `interventions.csv` 的内容逐字节不变。
- `measurements.csv` 不加 `stage_id`。存档没有记录它，按时间给每一行分配就是推算。读者可以用 `is_snapshot_stage` 得到有依据的信息：测量落在哪个阶段的窗口里。

### 3.4 数从哪里来

`dataset/rows_design.py` 新增不可变的 `StagePlace(stage_id, protocol_stage, name, is_snapshot_stage)` 和函数 `stage_rows(referenced, places)`。`ExportInputs` 加一个字段 `stages: tuple[StagePlace, ...]`，由 `assemble_inputs` 填好：

1. `_round_protocol` 已经查出唯一的轮次，以及这一轮所用的协议版本；它同时返回 `round_id`。
2. 取 `store.stages_of_round(round_id)` 中属于本实验的阶段。
3. 用 `workflow.naming.stage_place(protocol.stages, row.protocol_stage)` 得到序号和名字，不另写查名字的代码。

命令行和结果包都走 `assemble_inputs`，所以两边相同。不新增拒绝：序号未知不影响导出。

## 4. 各种情形

| 情形 | `stages.csv` |
| --- | --- |
| 旧轮次，序号从未记录 | 有 `stage_id`，序号和名字为空。不按提交次序或时间补，也不推荐读者这样补 |
| 停止后重做 | 两个不同的 `stage_id`，序号和名字相同。每个快照只列它自己的行用到的阶段 |
| 跳过的阶段 | 序号中间可以有空缺 |
| 协议后来出了新版本，改名或换了次序 | 名字和序号取自这一轮所用的版本，旧轮次不变 |
| 协议没有列阶段 | 序号为 1，名字为空 |
| 序号超出协议的阶段数，或名字是空文字 | 序号照写，名字为空 |
| 两个阶段同名 | 序号不同，名字相同 |

同一快照再次导出，阶段的内容不变：序号只写一次，已存的协议版本不能改。

不同协议的序号不能直接比较：第 2 阶段在一个协议里是开花，在另一个里可能是移栽。名字也是协议里自己取的，不是标准术语。wiki 要写明这两点。

## 5. 隐私、处理信息和留出数据

**自由文字。** 导出现在这样对待文字：操作员姓名变成假名（`pseudonym.py`），动作触发里的备注被去掉；`batch`、`plant_id`、处理的 `name`、协议的问题和假设等照原样导出，由 wiki 提醒不要写人名。

阶段名属于后一类，**照原样导出**：

- 换成假名就失去作为协变量的意义；程序也认不出哪个词是人名或地点。
- 所以 wiki 的“不要写人名”清单加上协议的阶段名，并说明也不要写地点。对外发布前要看一眼 `stages.csv`。
- `stage_id` 本来就在导出里；`actions.csv` 的新列用的是同一套编号。
- 以 `=`、`+`、`-`、`@` 开头的名字，由现有的 `spreadsheet_copy` 处理，因为该列是 Text。

**会不会透露处理。** 系统没有盲法功能，同一份导出里已有 `treatments.csv` 和 `units.csv`。阶段是整轮共用的，不说明哪个单元得到哪个处理；若有人把处理写进阶段名，也没有超出这两张表已经公开的内容。

**留出数据。** 新表不含批次、变量、测量值、时间或计数。行的来源是样本、动作、干预和窗口，**不看测量**，所以是否有留出的测量不会改变这张表。留出过滤和 `withheld.csv` 不改。

## 6. 结构版本

`schema.py` 加常数 `SCHEMA_VERSION = 2`，写进 `croissant.json` 的 `additionalProperty`，名为 `table_schema_version`。以前的导出没有这个属性，就是“版本 2 之前”。以后任何表或列的增删、改名、改类型都要加一；只改说明文字不加。

已有的读取程序：

- 没有删除、改名或移动任何列。多一个文件、多一个 `RecordSet`，`actions.csv` 末尾多一列。
- 按列名读取的程序不受影响；要求文件数或列数固定的程序要更新。
- 已经导出的数据集不改。要得到阶段，重新导出同一快照即可。
- 结果包在作物未描述时没有 `croissant.json`，这时有没有 `stages.csv` 就能区分新旧。

已核对：把 `stages.csv` 和这些引用加进现有黄金数据集，用 `mlcroissant` 读。样本和动作里混有空的 `stage_id`，`stages.csv` 里一行未知或全部未知，每张有 `stage_id` 的表行数都不变，空格读成 `None`。

## 7. 结果包

需要，而且在**同一个 PR** 里自动得到：结果包用同一个 `dataset_tables` 和 `TABLES`，所以每个数据文件夹、对应的 `spreadsheet/` 副本和 README 的列说明都会有 `stages.csv`。文件夹名和 README 的阶段名已经写好，不改。`src/growbridge/export/` **不需要改代码**，只加测试。

## 8. 与其他分支的次序

1. **`feat/received-row-owner`（PR #197）先合并。** 它不改 `dataset/` 和 `export/`，只与本设计都改 `Code-Structure-and-Extension-Points` 的不同行。合并后，晚归档的样本带的是收到时的阶段。更早归档的样本保持原来的 `stage_id`；本设计不修正，也不用窗口去改写。
2. **再合并本分支。** 它小，不碰 `workflow/`、设备或停止次序。
3. **最后是 `fix/export-stop-and-space`**（现在只有设计）。它并入 `main` 后，两边相遇的地方是：
   - `dataset/build.py`：它给写样本表的循环加 `check`；本分支在 `_Written` 加阶段集合，在 `_rows` 加一张小表。小表不用查 `check`。
   - `dataset/command.py`：它改拒绝和空间检查；本分支只改 `_round_protocol` 和 `assemble_inputs`。
   - 测试 `tests/dataset/`、`tests/export/`，以及 wiki 的 `Training-Dataset-Export`、`CLI-Reference`、`Run-a-Research-Round`：不同段落。

   它的空间系数不用改：新增的只有几行小表和动作表的一列。

次序反过来也能合并，只是冲突由本分支处理。

## 9. 要改的文件（开发的认领）

代码：

- `src/growbridge/dataset/schema.py`
- `src/growbridge/dataset/rows_design.py`
- `src/growbridge/dataset/rows_records.py`
- `src/growbridge/dataset/build.py`
- `src/growbridge/dataset/command.py`
- `src/growbridge/dataset/croissant.py`

测试：

- `tests/dataset_support.py`
- `tests/dataset/golden/`（新增 `stages.csv`；`actions.csv` 和 `croissant.json` 改变，其余十个文件必须不变）
- `tests/dataset/test_dataset_schema.py`
- `tests/dataset/test_dataset_rows_design.py`
- `tests/dataset/test_dataset_rows_records.py`
- `tests/dataset/test_dataset_build.py`
- `tests/dataset/test_dataset_croissant_reads.py`
- `tests/dataset/test_dataset_command.py`
- `tests/export/test_export_bundle.py`

文档，两种语言在同一个提交里：

- `docs/wiki/en/Training-Dataset-Export.md`、`docs/wiki/zh-CN/Training-Dataset-Export.md`：12 张表；`stages.csv` 一节；怎样连接；空值的意思；序号和名字的限制；测量用 `is_snapshot_stage`；`actions.csv` 的新列；自由文字清单；来自当前数据库的内容加上阶段序号；`table_schema_version`；`references` 不再只有 `variable_id`
- `docs/wiki/en/CLI-Reference.md`、`docs/wiki/zh-CN/CLI-Reference.md`：表的数目
- `docs/wiki/en/Run-a-Research-Round.md`、`docs/wiki/zh-CN/Run-a-Research-Round.md`：结果包一行提到 `stages.csv`
- `docs/wiki/en/Code-Structure-and-Extension-Points.md`、`docs/wiki/zh-CN/Code-Structure-and-Extension-Points.md`：`dataset/` 一行加上 `workflow/naming.py` 的 `stage_place`

更新日志：`changelog.d/feat-export-protocol-stage.md`（Added：阶段表和动作的阶段；说明旧轮次可能为空、旧导出要重新导出、阶段名照原样导出）。

## 10. 测试（先写）

1. **结构：** `COLUMNS` 加 `stages.csv` 和 `actions.csv` 的末列；其他表的 `stage_id` 列都引用 `stages.csv`；`SCHEMA_VERSION` 为 2 并出现在 `croissant.json`。
2. **`stage_rows`：** 序号已知、未知、工作流里找不到、名字为空、两个阶段同名；空的 `stage_id` 不成行。
3. **黄金文件：** 给固定样例加 `StagePlace`。重新生成后逐个核对，除第 9 节所列三个文件外都逐字节不变。
4. **引用：** 每个非空的 `stage_id` 都在 `stages.csv` 里。只在不可信样本、动作或干预里出现的阶段也有一行。
5. **从数据目录导出（`test_dataset_command.py`，真实的工作流和存档，模拟控制）：**
   - 停止后重做：两个 `stage_id`，序号和名字相同；
   - 轮次创建后保存协议的新版本，改名并换次序：导出仍是旧版本的名字；
   - 把 `protocol_stage` 改成空：序号和名字为空，导出成功，其他表不变；
   - 冻结后再交一份同一实验的运行单：再次导出逐字节相同；
   - 窗口与唯一的 `started_at` 相等时为 `true`；没有相等、有两个相等时整列为空。
6. **留出：** 登记留出前后 `stages.csv` 逐字节相同，留出的批次名和记录编号不在其中。
7. **动作：** 一次请求有多条记录时，`stage_id` 取最后归档的那条。
8. **`mlcroissant`：** 含空的 `stage_id` 和未知序号时，每个 `RecordSet` 的行数与 CSV 相同。
9. **结果包：** 每个阶段的文件夹都有 `stages.csv`，与命令行逐字节相同；`is_snapshot_stage` 为真的一行，序号与文件夹名一致；以 `=` 开头的阶段名在 `spreadsheet/` 里被处理，在 `data/` 里不变。
10. 现有的内存测试照旧通过；另运行 `tests/docs/`。

没有新的 `await`，不依赖 asyncio 的时序，3.11 由现有 CI 覆盖。

## 11. 不包括

- 不把阶段名对应到标准的生长阶段术语。本体术语要逐条确认，应另做一项。
- 不给手工测量补存阶段，不提供手工填写序号。
- 不导出第几次尝试、运行单编号、阶段的起止时间或停止原因。
- 不改快照的内容，不改变设备行为、审批和启动。序号只读；没有写设备的代码用到它，模型也没有得到新的工具（[控制与安全模型](../../wiki/zh-CN/Control-and-Safety-Model.md)）。

## 12. 决定

1. 阶段信息放在新表 `stages.csv`，每个阶段一行，同时给序号和名字；样本行不重复。
2. 序号没有记录时，序号和名字为空，导出照常进行，从不推算。
3. 名字取自这一轮所用的协议版本。
4. 只列导出的行用到的阶段和快照所冻结的阶段，所以同一快照的导出不随后来的运行单改变。
5. `is_snapshot_stage` 按窗口开始时间与 `started_at` 完全相等判断；不是唯一相等就整列为空。`measurements.csv` 不加 `stage_id`。
6. `actions.csv` 末尾加 `stage_id`，取自最后归档的记录。
7. 阶段名照原样导出，wiki 提醒不写人名和地点。
8. 数据集有自己的结构版本 `table_schema_version`，从 2 开始；没有这个属性表示更早。
9. 新表的行不由测量决定，留出数据不会从中看出来。
10. 结果包在同一个 PR 里得到同样的表，不改 `export/` 的代码。
11. 合并次序：PR #197、本分支、`fix/export-stop-and-space`。
