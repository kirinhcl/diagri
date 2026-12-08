# 引导：目录缺口的提议与确认即生效（设计）

**日期：** 2026-12-08 · **状态：** 已批准（2026-12-08） · **分支：** `claude/intelligent-mahavira-4909a9`

**它改了什么。** 这是 [2026-11-27 引导设计](2026-11-27-ai-guided-setup-design.md)第 4 块（目录提议）的设计，并推翻那份设计里的一项决定：

| 2026-11-27 设计 | 现在（研究者 2026-12-08 定） |
| --- | --- |
| §2 非目标"运行时的本地目录"；§5.0 第 5 条、§5.6：确认后生成补丁，维护者提交、部署后才可用 | **确认即生效。** 管理员确认的条目存进本部署数据库，只追加、带来源，确认后立刻可用；以后用一条命令并进 `catalog.toml` |
| §9：第 4 块一次做完变量和因子 | 第 4 块拆开：**4a 测量变量（本设计）**，**4b 处理因子**等第 3 块（人工施加的处理）合并后再做 |

原设计的其余部分不变：目录条目定义字段不可改、模型不能保存协议也不能确认条目、本体术语要人工核实才进 `refs`。

## 1. 意图

目录 v2 只有 1 个处理因子、1 个人工测量变量和 6 个传感器变量，大多数研究问题的一页草稿都会碰到缺口。现在页面只显示"目录里没有……需要先提议一个新条目"，却没有提议的入口，研究者就卡住了。研究者的原话：变量不在列表里为什么不能自己创建，明明 AI 可以填。

这一块让研究者在缺口处直接得到 AI 起草的条目，看过、改过之后提议，管理员确认，**确认后马上能在协议里用**。

目录统一仍然重要：数据要喂给作物基础模型的训练导出，跨实验必须是同一套变量定义。所以确认即生效的条目仍然只追加、定义字段永不改变、带来源，并且能原样并进随包目录。

## 2. 目标、非目标、反目标

目标
- 一页草稿的测量块是缺口时，AI 同时起草缺的人工测量变量；研究者能改、能自己从头填。
- 提议用目录加载时的同一套规则检查，不合格的当场指出哪一项。
- 管理员确认（重新验证身份）之后，条目立刻出现在引导选项里、能通过 `check_protocol`、能记人工测量、能冻结快照、能导出训练数据。
- 每个本地条目能追溯：谁提议、是不是 AI 起草的、哪次引导会话、谁确认、什么时候。
- 没有本地条目的部署，行为和今天逐字节相同（目录摘要、快照里的目录记录）。
- 一条命令把已确认的本地条目并进 `catalog.toml` 和 `catalog.lock.json`。

非目标
- 处理因子的提议（4b，等第 3 块）。服务器拒绝 `kind = "factor"` 和 `"sensor"` 的提议，不只是页面不给按钮。
- 新的物理量（`QUANTITIES` 是代码里的固定集合）。
- 本地条目的别名、弃用、`replaced_by`、`refs`。这些只在随包目录里做。
- 本地条目确认后的修改或删除。确认错了，就提议一个新 ID，旧的留着不用。
- 跨部署同步本地条目。

反目标（即使功能能用，出现这些也算失败）
- 模型确认了条目，或者模型的草稿不经人点"提议"就成了提议。
- 一个已确认条目的定义字段（`id`、`kind`、`quantity`、`unit`、`method`、`min`、`max`）变了，导致用它解析旧数据的结果变了。
- 不靠设备施加的因子经这条路进了目录（第 3 块之前没有东西核对它是否施加）。
- 没有本地条目的部署，目录摘要或快照内容变了。
- 训练导出里分不出哪些变量定义只在本部署存在。
- 确认之后，某处还在用启动时的旧目录，于是同一个 ID 在一个地方合格、另一个地方"不在目录里"。

## 3. 约束（来自现有代码）

- **目录对象只有一个入口。** `WorkflowService.catalog`（`workflow/service.py:140`）在 `runtime.py:642` 构造时取 `packaged_catalog()`。引导选项和答案检查、`check_protocol`、测量记录检查、测量任务、运行单检查、快照冻结和预览、报告统计、证据卡、导出包，都在使用时读 `workflow.catalog`（或 `deps.workflow.catalog`）。
- **有三处在启动时就把目录对象存了下来：** `EvidenceRoutes`（`workbench/evidence.py:109`、`:231`）、`project_outcomes`（`runtime.py:666`）、`HoldoutRegistry`（`runtime.py:698`，以及 `dataset/command.py:230`）。目录替换后它们会过时。
- **训练导出按当前目录解析测量。** `dataset/rows_records.py:43-55` 用 `catalog.resolve`，解析不了就 `ExportRefused`；`variables.csv` 优先用快照里冻结的条目（`rows_design.py:13-23`），但 `refs`、`unit_uo` 取当前目录。导出命令自己构造目录（`dataset/command.py:214`、`:230`，默认 `packaged_catalog()`），打开的数据库是 `archive`、`workflow`、`agents`。
- **目录摘要是 `catalog.toml` 全文的 sha256**（`catalog.py:224`），连同版本号和用到的完整条目写进每个快照（`Catalog.snapshot_record`）。`croissant.py:156-157` 只导出版本号，不导出摘要。代码里没有任何地方读 `catalog.lock.json`，只有 `tests/vocab/test_vocab_lock.py`。
- **目录规则在 `catalog.py` 的私有函数里：** `_entry`（`Variable` 模型）、`_check_entries`（ID 格式、重名、别名）、`_check_variable`（物理量、人工条目要有方法、`min ≤ max`、`refs` 前缀）。直接 `Catalog(...)` 构造会绕过它们。
- **单位是 UCUM 写法**（导出列名 `unit_ucum`），目录里没有单位白名单；`unit_aliases` 把简写（`C`、`ppm`）映射到规范写法。
- **管理员与重新验证。** 工作台有 `fresh` 依赖（`require_operator(..., recent=True)`）和 `access.require_admin`；`access is None`（单用户模式）时每个登录的操作员都按管理员处理（`api.py:654`、`:661` 的写法）。模型身份走 `authorization` 头，`kind == "model"`。
- **证据关系的只追加模式**（`archive/evidence_ledger.py`）：提议表带 `seq`；审阅表和撤回表以提议 ID 为主键、`INSERT OR IGNORE`，第一条留下；状态读取时推算。
- **起草工具**（`guide/draft_tool.py`）：测量块是"答案或 `gap{wanted, reason}`"；缺口记成引导事件 `{"gap": {...}}`（`guide/sheet.py`、`guide/store.py`）。本部署作物表 `guide_crops` 是已有的运行时本地登记先例，但物种编号是全局的 NCBI 编号，变量 ID 的含义却在这里定义，所以本地变量需要自己的摘要和冲突检查。
- **收件箱**（`workbench/reads.py:339` `/inbox`）按种类汇总待处理事项并按可见性过滤。

## 4. 方案

研究者先定了"确认即生效"（相对于原设计的"补丁 + 部署后生效"）。考虑过的实现方式：

1. **数据库账本 + 合并目录，确认时替换（选定）。** 提议、审阅、撤回三张只追加的表放在 `workflow` 数据库；确认后用"随包目录 + 已确认的本地条目"合成新目录，经同一套规则检查，替换 `workflow.catalog`。改三处启动时的目录引用、导出命令、快照记录和导出元数据。随数据库一起备份；来源记录完整。
2. **数据目录里的本地 TOML 文件。** 确认时追加到 `data_dir/catalog.local.toml`。并入时容易复制，但不在数据库的异地备份里，也没有提议和审阅记录。没选。
3. **协议里自带变量定义。** 违反"不改 `ResearchProtocol`"的非目标。排除。
4. **确认后重启服务才生效。** 省掉三处引用的修改，但为一个词条重启温室服务不值得。没选。

另外两项由作者定（批准前请核对）：
- **AI 起草放在现有的一页起草调用里**（不另起一次调用）：测量块给缺口时，同一次调用里起草缺的条目。缺口一出现表单就是填好的，不多花一次调用。
- **处理块的缺口这次没有提议入口**，页面说明新因子要等第 3 块。

## 5. 设计

### 5.1 流程

1. 研究者写问题、点"起草"。测量块是缺口：页面显示 `wanted`，下面列出 AI 起草的条目（0–3 个），每个带"提议"按钮；另有"自己填一个"。
2. "提议"打开预填的表单（`kind` 固定为人工测量），研究者可以改任何字段。提交后服务器检查（5.3）；不合格就在对应字段下说明。合格的成为待确认的提议。
3. 管理员确认或驳回（5.5）。单用户模式下研究者自己就是管理员：表单提交后，同一处就有"确认"按钮，点了先重新输入密码。
4. 确认后，条目立刻进入当前目录（5.6）。页面把这个提议标为"已生效"，测量块给出"重新起草测量"和"自己选"两个按钮；测量编辑器的列表里已经有它。
5. 以后维护者用 `growbridge catalog fold`（5.9）把本地条目并进随包目录；部署后本地条目显示为"已发布"。

### 5.2 起草：缺口带上条目草稿

- `draft` 工具里，测量块的缺口对象加一个可选的 `entries` 数组（最多 `MAX_DRAFTED_ENTRIES = 3` 个），每项：`id`、`label_en`、`label_zh`、`quantity`（枚举，取自 `QUANTITIES`）、`unit`、`method`、`min`、`max`（数值或 null）。不让模型给 `kind`，代码填 `manual`。处理块的缺口结构不变。
- 提示词加一段：测量块给缺口时，为每个缺的人工测量变量起草一个条目；`id` 用小写英文和下划线；`unit` 用 UCUM 写法（例：`cm`、`g`、`1`、`[ppm]`）；`method` 写清楚怎么测，能让另一个人照做；`label_zh` 和 `label_en` 都要给；不要起草处理因子。
- 服务器对每个起草的条目跑 5.3 的检查。合格的进 `DraftBlock.entries`；不合格的单个丢弃，丢弃原因进 `DraftBlock.entries_dropped`（每条 `{"id": ..., "problem": ...}`），不连累缺口本身。
- 引导事件里缺口记为 `{"gap": {"wanted", "reason", "entries": [...], "entries_dropped": [...]}}`，就是 AI 原始草稿的记录。`Shown` 增加 `entries`、`entries_dropped`，页面据此显示。

### 5.3 提议的检查（服务器）

一个提议只是一个目录条目：`id`、`kind`、`label_en`、`label_zh`、`quantity`、`unit`、`method`、`min`、`max`。检查函数 `proposal_problems(entry, catalog, ledger)` 返回问题列表（空即合格），每个问题带字段名，用于在表单字段下显示：

- 能构造成 `Variable`；`kind` 必须是 `manual`（4b 再放开 `factor`），其他值是 `factor_deferred` 或 `kind_not_allowed`。
- 复用 `catalog.py` 的规则（把 `_check_entries`、`_check_variable` 提成公开的 `check_entries`，不复制逻辑）：ID 格式、物理量在 `QUANTITIES` 里、人工条目要有方法、`min ≤ max`。
- `id` 不能等于当前目录（含本地条目）里的任何 ID 或别名，也不能等于另一个**已确认**的提议的 ID。两个待确认的提议可以同 ID；先确认的那个生效，后一个确认时就会因 ID 已占用被拒。
- `label_en`、`label_zh` 去掉首尾空白后非空，各不超过 80 字；`method` 不超过 500 字。
- `unit`：非空、不含空白、不超过 32 字；如果是 `unit_aliases` 的键（如 `C`），提示改用规范写法（`Cel`）。不做 UCUM 完整语法校验。
- 不收 `aliases`、`deprecated`、`replaced_by`、`refs`（非目标）。

### 5.4 存储：目录提议账本

新模块 `vocab/proposals.py`，类 `CatalogProposals`，命名空间 `catalog_proposals`，放在 `workflow` 数据库。仿照 `evidence_ledger.py`：

```
catalog_proposals(id TEXT PRIMARY KEY, seq INTEGER NOT NULL, entry TEXT NOT NULL,
  proposed_by TEXT NOT NULL, drafted_by TEXT, guide_session_id TEXT, draft_id TEXT,
  project_id TEXT, at REAL NOT NULL)
catalog_proposal_reviews(proposal_id TEXT PRIMARY KEY,
  decision TEXT NOT NULL CHECK (decision IN ('confirmed','rejected')),
  reviewer TEXT NOT NULL, note TEXT NOT NULL, at REAL NOT NULL)
catalog_proposal_withdrawals(proposal_id TEXT PRIMARY KEY, actor TEXT NOT NULL,
  reason TEXT NOT NULL, at REAL NOT NULL)
```

- `entry` 是条目的规范 JSON（`content_digest` 用的同一种排序写法）。`proposed_by` 是 `operator:<id>`。`drafted_by` 是 `model:guide`（研究者从 AI 草稿提议的，不论改没改）或空（自己填的）。`guide_session_id`、`draft_id`、`project_id` 指回引导会话；从目录页直接提议时为空。
- 状态读取时推算：有撤回 → `withdrawn`；有审阅 → `confirmed` 或 `rejected`；否则 `pending`。已确认的再按随包目录推算显示状态：随包目录里有同 ID 且定义摘要相同 → `released`；同 ID 但定义不同 → `conflict`（5.6）。
- 没有任何 `UPDATE` 或 `DELETE`。撤回只对 `pending` 有效；对已审阅的提议撤回、对已撤回的提议审阅，都被拒（`catalog_proposal_not_pending`）。审阅和撤回重复提交时保留第一条（`INSERT OR IGNORE`），和证据关系一样。
- `confirmed_entries()` 按 `seq` 返回所有已确认、未撤回的条目。
- 提议没有自由文本的"理由"字段：AI 的缺口理由留在项目内的引导会话里，不随提议对全部操作员可见。审阅附的 `note` 可以写。

### 5.5 确认、驳回、撤回：谁能做

| 动作 | 谁 | 身份要求 |
| --- | --- | --- |
| 提议 | 任何操作员（`DESIGNERS`） | 登录即可；模型身份被拒 |
| 确认、驳回 | 管理员；单用户模式下任何操作员 | `fresh`（重新验证身份）；模型身份被拒 |
| 撤回（仅待确认的） | 提议人或管理员 | 登录即可 |

- 管理员可以确认自己提的提议（单用户模式下只能这样）。
- 确认前对这个提议重跑一遍 5.3 的检查（提议之后目录可能变了）。确认在一个事务里做两件事：写审阅行；用写入后的全部已确认条目重建合并目录，通过 5.6 的检查、且这个条目没被排除才提交。检查不过（比如这个 ID 刚被另一个提议占用），整个确认回滚，返回 `catalog_id_taken` 或 `catalog_proposal_invalid`。
- 有待确认的提议时，管理员的收件箱出现 `catalog_proposal` 一类，每个提议一条，链接到目录页（5.8）。

### 5.6 合并目录与替换

`vocab/catalog.py` 加 `merged_catalog(packaged: Catalog, local: Sequence[Variable]) -> MergeResult`，`MergeResult` 含 `catalog` 和 `conflicts`：

- 本地条目的 ID 在随包目录里、定义摘要相同 → 已发布，跳过（随包条目带着 `refs` 和标签胜出）。
- ID 在随包目录里、定义不同 → **冲突**：本部署保留本地条目（本部署的旧数据是按本地定义记的），随包的同 ID 条目在本部署里不出现；冲突列进 `conflicts`。最可能的来由：维护者 `fold` 之后、提交之前又改了某个定义字段（比如 `method` 的错字）；或者另一部署把同 ID 的不同定义并进了随包目录。两边都不能再改，所以冲突是永久的。
- 本地 ID 和随包条目的**别名**相同（随包目录后来给某个传感器加了别名）→ 同样按冲突处理：本地条目保留，随包条目的那个别名在本部署里去掉。
- 合并后的条目表用 `check_entries` 再查一遍，不绕过规则。一个本地条目经上面的处理仍过不了检查（理论上不该发生），就把它排除，记进 `conflicts`。
- **启动永远不因本地条目失败**（作者决定）。这个服务同时驱动水泵和插座，控制器可用比目录严格更要紧。随包目录本身不合格时照旧报错（那是代码发布的问题，CI 会挡住）。
- 冲突不发常驻提醒（维护者对它无能为力）：启动时写一条警告日志；目录页里那个提议的状态是"冲突"，并写明两边的定义摘要。
- `version` 等于随包目录的版本。`digest`：没有（未发布的）本地条目时等于随包目录的摘要；有的时候是 `sha256(随包摘要 + "\n" + 本地条目按 ID 排序的规范 JSON)`。`Catalog` 新增 `local_ids: frozenset[str]`（默认空）。
- `Catalog.snapshot_record` 在用到的变量里有本地条目时，加一个 `"local": [...]` 键（排序的 ID 列表）；没有时不加这个键，所以没有本地条目的部署，快照内容和今天一样。

替换：
- 启动时（`runtime.build_runtime`）：打开账本，`merged_catalog(packaged_catalog(), proposals.confirmed_entries())`，把结果传给 `WorkflowService(catalog=...)`。有冲突时按上面的规则处理，写一条警告日志。
- 确认成功后，服务把新的合并目录赋给 `workflow.catalog`（重新绑定属性，`Catalog` 本身仍不可变）。
- 三处启动时存下的引用改成每次读：`EvidenceRoutes` 改为接收 `workflow`（或一个返回当前目录的函数）；`project_outcomes` 和 `HoldoutRegistry` 改为接收 `Callable[[], Catalog]`。`dataset/command.py` 用它自己加载的合并目录。

### 5.7 训练导出

- `dataset/command.py` 的 `_inputs`：从已打开的 `workflow` 数据库读已确认条目（库里没有这个命名空间的表时当作没有），用 `merged_catalog` 得到目录，传给 `assemble_inputs` 和 `HoldoutRegistry`。导出命令只读，不迁移数据库。
- `variables.csv` 加一列 `local`（布尔）：这个变量的定义是否只在本部署存在（在 `catalog.local_ids` 里）。
- `croissant.py` 加 `current_catalog_digest`（当前合并目录的摘要），以及 `local_variable_ids`（本次导出用到的本地变量，排序；没有时为空列表）。
- 测量的解析照旧用当前目录（现在是合并目录），所以本地变量的测量能导出。

### 5.8 页面

引导页（`pages/guide-sheet.js`）测量块是缺口时：

```
⚠ 目录里没有"叶绿素相对含量（SPAD）"
   AI 起草的条目：
   ┌ leaf_chlorophyll_spad · 叶绿素相对含量 / Leaf chlorophyll (SPAD)
   │ 物理量 score · 单位 1 · 范围 0–80
   │ 方法：SPAD-502 在每株第三片展开叶中部读三次取平均
   └ [提议]                                   状态：—
   [自己填一个]
```

- 表单字段：ID、中文名、英文名、物理量（下拉，`QUANTITIES`）、单位、方法、最小值、最大值。服务器问题显示在对应字段下。
- 提议后状态：待确认 → 已生效 / 已驳回（附说明）/ 已撤回。待确认时，提议人看到"撤回"；管理员（单用户模式即本人）看到"确认""驳回"，点后走现有的重新验证流程。
- 已生效：显示"重新起草测量"（现有的重新起草，保留已定的块）和"自己选"（打开测量编辑器）。
- 处理块是缺口时，只加一行说明："新的处理因子要等'人工施加的处理'上线后才能提议"，没有按钮。

新页面 `#/catalog`（目录）：
- 列出本部署的提议，待确认的在最上面；每条显示条目字段、状态（待确认、已确认、已发布、冲突、已驳回、已撤回）、提议人、是否 AI 起草、确认人和时间；引导会话链接只对提议人和管理员显示（实现时定，2026-12-08：原写“能看到那个项目的人”。提议记录不带项目权限的判断，照提议人和管理员这条更窄的规则给；同项目的其他人从引导页本身就能看到这个会话的提议）。
- 管理员在这里确认、驳回；提议人在这里撤回。也能"自己填一个"提议（不经引导）。
- 随包条目只读列出，方便查重。

中英文 i18n 键一一对应。

### 5.9 并入随包目录：`growbridge catalog fold`

```
growbridge [--config ...] catalog fold --vocab-dir <仓库>/src/growbridge/vocab
```

（实现时定，2026-12-08：没有 `--data-dir`。部署的数据目录和其他命令一样，从 `--config` 指定的配置读出；`data_dir` 里没有 `workflow.sqlite3` 时，命令说出路径、以 1 退出，不创建任何文件。）

- 读部署数据库里已确认、未发布的本地条目，和 `<vocab-dir>` 里的 `catalog.toml`、`catalog.lock.json`。
- 某个 ID 在那份 `catalog.toml` 里已有（作 ID 或别名）、定义不同 → 跳过这个，列出来；其余照常并入（作者决定：全部拒绝会让这个部署以后再也并不进任何条目）。全都跳过时不写文件。
- 其余的：按确认顺序追加到 `catalog.toml` 末尾（`refs = []`），`version` 加 1，在锁文件里加新版本的摘要和每个新条目的定义摘要。写完用 `load_catalog` 和锁文件规则自检一遍。
- 命令最后提示：提交前不要改并入条目的定义字段（`id`、`kind`、`quantity`、`unit`、`method`、`min`、`max`），否则部署后会和本地条目永久冲突；标签和 `refs` 可以改。
- 维护者随后跑测试、提交、部署。部署后本地条目在合并时自动"已发布"，页面显示"已发布"。

### 5.10 路由小结

| 路由 | 用途 |
| --- | --- |
| `GET /catalog` | 随包条目和本地提议（含状态） |
| `POST /catalog/proposals` | 提议；体里可带 `guide_session_id`、`draft_id`、`from_draft` |
| `POST /catalog/proposals/{id}/review` | 确认或驳回，`fresh` + 管理员 |
| `POST /catalog/proposals/{id}/withdraw` | 撤回 |
| `GET /guide/sessions/{id}` | 改：缺口块带 `entries`、`entries_dropped`，以及从这个会话提出的提议和状态 |
| `GET /inbox` | 改：管理员看到 `catalog_proposal` 项 |

新的拒绝码在 `denial_codes.py` 登记，带中英文说明：`catalog_proposal_invalid`、`catalog_id_taken`、`catalog_proposal_not_pending`。（实现时定，2026-12-08：`catalog_factor_deferred` 不单独登记。提议处理因子时按 `catalog_proposal_invalid` 拒绝，`params.problems` 里 `kind` 字段的问题码是 `factor_deferred`（5.3 已经这样命名）：一个表单只有一种拒绝，问题写在对应字段下。）

### 5.11 文档

- wiki《变量目录》中英文：本地条目、确认即生效、冲突状态、`catalog fold`、导出的 `local` 列。
- wiki《引导建立协议》中英文：缺口处的提议和确认。
- wiki《CLI 参考》：`catalog fold`。
- 2026-11-27 设计：§2 非目标、§5.0 第 5 条、§5.6、§9 改为指向本设计。

## 6. 测试

- **提议检查（单元）：** 合格的人工条目；`factor`、`sensor` 被拒；ID 格式不对、和随包 ID 或别名重名、和已确认提议重名；物理量不在集合里；人工条目没方法；`min > max`；单位带空白或是别名键。每个问题带字段名。
- **账本：** 只追加；第一条审阅留下；撤回只对待确认有效；状态推算；`confirmed_entries` 的顺序。
- **合并目录：** 没有本地条目时摘要、快照记录和随包目录完全一样；有本地条目时摘要不同且确定；同定义同 ID → 已发布并跳过；不同定义 → 冲突、本地胜出；合并后仍走 `check_entries`。
- **替换：** 确认后，引导选项、`check_protocol`、测量记录检查、证据卡检查、预留结果都认得新 ID（覆盖三处原来存了旧目录的地方）；确认回滚时目录不变。
- **权限：** 模型身份不能提议、不能确认；非管理员（多用户）不能确认；没有重新验证不能确认；单用户模式下本人能确认。
- **起草：** 测量缺口带合格条目 → 进 `entries`；一个不合格 → 只丢那个；起草了因子 → 丢弃；处理缺口不带条目。
- **导出：** 用了本地变量的轮次能导出，`variables.csv` 的 `local` 为真，`croissant` 列出本地 ID 和摘要；导出命令只读。
- **`catalog fold`：** 写出的文件过 `load_catalog` 和锁文件检查（复用 `test_vocab_lock.py` 的断言）；冲突时不写文件。
- **页面（`node --test`）：** 缺口里的条目卡片、表单问题显示、各状态的按钮、处理缺口的说明；中英文键对应。
- 全部测试在 Python 3.11 下过（CI）。

## 7. 留给实现者

- `vocab/proposals.py` 内部怎么拆（账本类、检查函数、服务对象）；路由放在新的 `workbench/catalog.py`。
- 冲突的警告日志和目录页上的文案。
- 目录页的排版细节（照工作台现有样式）。
- `fold` 追加 TOML 的格式化写法（和现有条目一致即可）。

## 8. 最容易出问题的地方

- **漏掉存了旧目录的地方。** 测试要在确认后逐个走一遍使用方；新增使用方以后，也要读 `workflow.catalog`，不能在构造时存下来。
- **"没有本地条目时完全一样"被悄悄打破。** 用一个测试把随包目录的摘要和快照记录钉住。
- **两个部署定义同一个 ID，或并入后又改了定义字段。** 冲突是永久的。`fold` 跳过冲突并提示不要改定义字段；本部署以本地定义为准；导出用 `local` 列把本地定义标出来，训练数据的使用方能据此处理。
- **合并失败拖垮启动。** 测试要覆盖：随包目录新加的别名撞上本地 ID、同 ID 不同定义，服务都照常启动。
- **确认错了收不回。** 这是只追加的代价。表单提交前把条目完整预览一遍，确认按钮旁边写明"确认后定义不能再改"。
