# 结果一键导出：把做完的轮次打包下载：设计

**日期：** 2026-11-28 · **状态：** 待批准 · **前置：** 训练数据集导出（`growbridge export-dataset`，`dataset/`）、多用户权限（`workbench/scope.py` 的 `project_read`，`workbench/visibility.py` 的 `READ_RULES`）、留出登记（`research/holdout.py`）

标注：**[用户]** = 用户明确表态；**[设计方]** = 设计方的决定，审阅时可推翻；未标注 = 由现有代码直接推出。

## 1. 意图

使用者做完一轮或一系列实验后，想一键把结果（分析结果、数据结果等）下载下来 **[用户]**。下载下来做两件事 **[用户]**：

1. 在本地自己查看；
2. 发给其他 AI 模型做进一步分析。

现状：工作台里没有任何导出或下载按钮。已有的出口都不适合这个用途：

- 旧仪表盘的"导出 CSV"（`api.py` `/history/export.csv`）只导出原始环境读数，而且不在工作台里。
- `growbridge export-dataset` 只能在命令行用；它输出的 CSV 不防公式注入，wiki 明确写着"不要用电子表格打开"。
- 研究报告只在轮次页上显示（`GET /wb/rounds/{id}/report` 返回 JSON），没有下载按钮；快照内容没有任何接口能读。

## 2. 目标、非目标、反目标

**目标**

- G1 一轮实验的数据快照冻结并通过校验后，使用者能在工作台一键下载这一轮的结果包（zip）**[用户]**。
- G2 一键下载整个项目：项目里所有可导出的轮次一起打包 **[用户："一系列实验"；设计方：按项目打包]**。
- G3 包里有给人看的：报告的 Markdown 版，Excel 能安全打开的 CSV；也有给机器和 AI 看的：原始 JSON、原样的 CSV 和 `croissant.json`，外加一份 `README.md` 说明每个文件和每一列 **[用户：本地查看 + 发给 AI；设计方：具体文件]**。
- G4 按钮放在多处 **[用户：可以多个地方]**：项目页页头（导出整个项目），项目页轮次列表每行一个图标（导出该轮），轮次页页头（导出本轮）**[设计方：具体位置]**。

**非目标**

- 没冻结快照的轮次：按钮置灰，并写明原因，不导出半成品数据 **[用户选 A]**。
- 后台生成后通知下载、导出排队和进度 **[用户选方案 ①]**。等将来真遇到单个包大到现场生成不可行再加。
- 阶段页的按钮：轮次包会收录这一轮各阶段冻结的全部快照（§4.4），阶段单独导出没有额外价值 **[设计方]**。
- 宽表透视（一行一个时间点、一列一个传感器）、xlsx、PDF **[设计方]**。第一版只做 CSV 和 Markdown。
- 原样导出快照里的 JSONL 文件：其中可能含有现在被留出的结果，见 §4.4 **[设计方]**。
- 命令行导出命令、旧仪表盘：都不改。

**反目标**（做成这样就算失败）

- 包里出现现在被留出的结果值（留出登记以导出时为准），或者出现使用者没权读的项目和轮次。
- 导出时卡住守护进程的事件循环，耽误设备控制、保护规则或水泵关断。
- 用 Excel 打开"给人看"的 CSV 时，有单元格被当成公式执行。
- 生成失败，却给使用者一个残缺的 zip，看起来像成功了。
- 包里的数字和轮次页、研究报告上的数字对不上。

## 3. 约束

- **数据来源唯一**：数据表一律从冻结快照经 `dataset/build.py` 的现有逻辑生成。留出过滤（`development_filter`）、操作员化名（`Pseudonymizer`，密钥 `export/pseudonym.key`）、导出后才更正的记录计数，都沿用 `export-dataset` 的做法，不另写一套。
- **快照和轮次的关系**（代码现状）：
  - 每个阶段冻结自己的快照，时间窗从该阶段开始到它结束（`agents/handlers_researcher.py` `_window`）。
  - 轮次只记一个 `snapshot_id`，就是把轮次推进到 `analysis` 的那个；只有快照完整并通过校验时才会写进去（`handlers_researcher.py` `_advance`）。
  - 一份报告可以引用多个快照，包括其他轮次的快照（`agents/handlers_report.py` `PublishInput.snapshots`）。
- **快照收进包之前要过校验**：`snapshot.complete` 为真、`snapshots.verify(archive, id)` 通过、`archive.is_invalid(id)` 为假。和分析运行、报告发布的门槛一致。
- **留出**：留出登记要求在结果数据产生之前完成（数据已存在就拒绝登记），登记后被留出的结果不进入任何快照，也不进入模型工具。所以按设计，快照、分析输出和报告都不含被留出的值。导出照样按导出时的登记再过滤一遍，作为兜底（§4.4）。
- **报告文件的摘要校验**：沿用 `rounds.py` 的 `_report_artifact` / `_report_path` 做检查（文件在数据目录内、不超过 `MAX_REPORT_BYTES`、摘要匹配），但导出时要捕获它们抛出的 `Denied`，改成"不放 `report/`，在 README 里写明原因"（§4.4）。
- **权限**：与读这个轮次或项目相同。项目导出用 `workbench/scope.py` 的 `project_read`，轮次导出用 `visible_round` 的同一检查。两条新的 GET 路由都要登记进 `workbench/visibility.py` 的 `READ_RULES`，否则现有测试会失败。单用户模式下没有多用户限制，行为不变。
- **分析运行的记录**：`research_runs` 表只存 id、方案、快照、脚本摘要、起止时间、退出码、是否超时、启动人、是否中断。stdout 和 stderr 不保存：只在 `POST /wb/analysis/runs` 的回复里出现，而且截到 4000 字。运行目录 `data_dir/analysis/<run_id>/out` 会保留在磁盘上。
- **CSRF**：GET 属于安全方法，`check_browser` 直接放行，不需要 UI 头，也不需要重新认证。
- **工作台既有约定**：拒绝一律用 `Denied`，带 `code` 和 `reason`；新的 reason 要进 `denial_codes.py`，同时补齐中英文 i18n（`denials.en.js` / `denials.zh.js`）。
- **代码规模**：新增或修改的代码，每个文件不超过 800 行，每个函数不超过 30 行，嵌套不超过 3 层。

## 4. 方案

### 4.1 三种做法（已选 ①）

| 做法 | 说明 | 取舍 |
| --- | --- | --- |
| **① 服务器现场打包，点按钮直接下载 zip** | 新增两个 GET 路由；服务器复用 `dataset/` 生成表格，加上报告、分析运行和 README 打成 zip | 改动最少，和系统现有做法一致（旧仪表盘的 CSV 也是服务器生成）；权限和留出过滤全在服务器上做 |
| ② 浏览器自己拼 zip | 前端调现有 JSON 接口取数据，在浏览器里打包 | 快照内容本来就没有接口，服务器那边照样要加；权限和留出过滤不能交给浏览器；前端还要引入一个 zip 库 |
| ③ 后台生成，做好了再通知下载 | 点按钮后后台慢慢生成，存进档案，做好了提醒用户来下载 | 适合几个 GB 的大包，但要多做排队、进度、过期清理一整套；现在用不上 |

**选 ① [用户]**。③ 可以以后在 ① 的打包函数上加，打包函数不必改。

### 4.2 路由

| 路由 | 作用 | 成功响应 |
| --- | --- | --- |
| `GET /wb/rounds/{round_id}/export` | 导出一轮 | `application/zip`，`Content-Disposition: attachment; filename="diagri-<项目短名>-round-<n>.zip"` |
| `GET /wb/projects/{project_id}/export` | 导出项目里所有可导出的轮次 | `application/zip`，文件名 `diagri-<项目短名>.zip` |

- 文件名只含 ASCII：项目名转成 slug，如果转完为空就用项目 id 的前 8 位 **[设计方]**。
- 语言：带查询参数 `lang=en|zh`，默认 `en`，决定 `README.md` 和 `report.md` 的文字语言。CSV 的表头和 `croissant.json` 始终是英文，因为它们是机器用的结构 **[设计方]**。
- **可导出的轮次**：`round.snapshot_id` 不为空，并且这个快照现在没有作废、点击导出时重新校验仍然通过。这里不看轮次状态：已交付、分析中、已中止的轮次，只要满足上面这条都可导出，README 写明轮次状态 **[设计方]**。已中止的轮次也导出，是因为冻结的数据是真实数据。
- **拒绝**：
  - 未知轮次和无权读的轮次，按现有规则拒绝。
  - 轮次没有快照：`state` / `export_not_ready`（新增）。
  - 快照已作废：`state` / `snapshot_invalidated`（现有）。
  - 快照重新校验失败：`snapshot_incomplete` / `snapshot_fails_verification`（现有）。
  - 兜底留出过滤真的扣下了值（`withheld_at_export > 0`，按 §3 的说明正常情况下不会发生）：拒绝整个轮次的导出，`state` / `export_holdout_conflict`（新增）。不尝试只删掉部分内容，因为报告里的估计值没法逐值过滤 **[设计方]**。
  - 项目导出时，一个可导出的轮次都没有：`state` / `export_not_ready`。
  - 整包超过上限：`state` / `export_too_large`（新增，§4.5）。
- **原则**：除了上面这几种拒绝，缺了某一部分（报告没发布或摘要不符、没有分析运行、`build_dataset` 拒绝了某个快照、`croissant.json` 缺信息、`outputs/` 超过上限），都照样导出其余内容，并在 README 里逐条写明缺了什么、为什么缺。这样页面显示"可导出"时，点下去就一定能拿到一个包 **[设计方]**。
- **执行方式**：打包在 `asyncio.to_thread` 里跑。zip 先写进 `tempfile.SpooledTemporaryFile`（小包留在内存，大包落到磁盘），写完、校验通过后再整体发送。生成中途出错就返回错误，绝不发出半个 zip **[设计方，对应反目标]**。

### 4.3 可导出状态在页面上的表示

- `round_json`（`GET /wb/rounds/{id}`）增加一个字段 `export: {"ready": bool, "reason": str | null}`。
- `GET /wb/projects/{id}` 的 `rounds` 每一行也带上同样的 `export` 字段；项目本身增加一个字段 `export_ready`，只要有一轮可导出就为真。
- 页面上的判定只看两条：`snapshot_id` 不为空，并且这个快照没有作废。两条都只是查表，不重新计算摘要，项目页不会因此变慢。摘要的重新校验留到点击导出时做；那时校验失败属于罕见情况（文件被改过），按 §4.2 拒绝，可以接受 **[设计方]**。

### 4.4 一轮的包内容

```
diagri-<项目短名>-round-<n>/
├── README.md                 说明：这是什么、来自哪个项目和轮次、快照 id 和覆盖率、报告标签、
│                             每个文件的用途、每张表每一列的含义（从 dataset/schema.py 生成）、
│                             哪些内容没放进来以及原因
├── report/
│   ├── report.md             报告的可读版：标签、结论、效应估计、理由、局限、未解决问题、下一轮建议、摘要
│   └── report.json           报告原件，和 GET /wb/rounds/{id}/report 读到的是同一个文件、同一份摘要
├── analysis/                 冻结分析脚本跑过才有；每次运行一个子目录
│   └── <run_id>/
│       ├── run.json          由 research_runs 那一行生成（状态、退出码、是否超时、起止时间、脚本摘要、快照 id）
│       ├── script.py         冻结的脚本
│       ├── stdout.txt / stderr.txt   只有本功能上线后的运行才有，见下
│       └── outputs/…         脚本写出的文件（data_dir/analysis/<run_id>/out 里的内容）
├── protocol.json             这一轮所用的实验方案版本
├── data/                     给机器和 AI 用：每个快照一个子目录
│   └── stage-<k>-<snapshot短id>/   dataset/build.py 原样输出的 11 张 CSV 和 croissant.json
└── spreadsheet/              给人用：目录结构和 data/ 相同，表格已防公式注入，可以直接用 Excel 打开
```

各部分的规则：

- **收哪些快照**：这一轮各阶段冻结的全部快照，只要通过 §3 的校验并且没作废，都收进来，每个快照放一个 `data/` 子目录。快照按阶段顺序编号。没过校验或已作废的不收，README 列出它们和原因 **[设计方]**。`round.snapshot_id` 只决定这一轮能不能导出（§4.2），不限制收哪些快照。
- **报告引用了其他轮次的快照时**：不把那些快照复制进这一轮的包。README 列出这些快照，以及它们各自属于哪个轮次，并提示"导出整个项目可以拿到全部数据" **[设计方]**。
- **report/**：
  - 报告还没发布，或者文件缺失、摘要不符时，不放这个目录，README 写明原因。
  - 报告标着"需要复核"时照样放进来，README 和 `report.md` 顶部都写明它的标签 **[设计方]**。
- **analysis/**：
  - 收这一轮所有快照上的运行，每次运行一个子目录，所以一个快照最多一次。没冻结脚本或者没跑过时，不放这个目录。跑失败、超时或中断的照样放进来，`run.json` 里有状态。
  - **stdout 和 stderr 从现在开始保存**：运行结束时，`AnalysisRunner._finish` 把完整的 stdout 和 stderr 写到 `data_dir/analysis/<run_id>/stdout.txt` 和 `stderr.txt`，和 `out/` 放在一起。这样不用改数据库表结构；单个文件的上限沿用分析沙箱现有的输出上限。本功能上线前的运行没有这两个文件，README 写明"这次运行在保存输出之前完成" **[设计方]**。
  - **大小上限**：每次运行的 `outputs/` 总大小设上限（默认 200 MB，可配置，名字见 §6）。超过上限就不放 `outputs/`，README 写明原因 **[设计方]**。
- **data/**：每个子目录的内容与 `growbridge export-dataset` 对同一快照的输出相同，只是不写到磁盘目录。
  - `build_dataset` 及其输入组装会因为一些原因拒绝快照（快照早于变量目录的记录、一个实验对应多个项目、方案版本或轮次、方案版本没保存，见 `dataset/source.py` 和 `dataset/command.py` `_inputs`）。被拒的快照不放表格，README 写明拒绝原因，包里其余内容照样导出 **[设计方]**。
  - `croissant.json` 需要许可证、创建者和作物分类信息：
  - 许可证固定写 `"Not released: internal export from DiAGRI"`；
  - 创建者写项目名；
  - 实验方案的作物分类不完整（`taxon_problems` 非空）时，**表格照样导出**，不放 `croissant.json`，README 写明原因。

  这要求把 `build_dataset` 里"表格生成"和"Croissant 校验"拆开：前者不受许可证和作物分类信息影响 **[设计方]**。命令行 `export-dataset` 的行为不变，照样严格拒绝。
- **spreadsheet/**：
  - 只处理 schema 里类型为 `Text` 的列：值以 `=`、`+`、`-`、`@`、制表符或回车开头时，前面加一个单引号 `'`。数字列不动，所以负数不会被误加引号。
  - 文件开头加 UTF-8 BOM，免得 Excel 把中文认成乱码。
  - 其余与 `data/` 完全相同 **[设计方]**。
- **不放进包里的东西**：快照原始的 `*.jsonl` 和 `manifest.json`，证据卡，对话记录，阶段历史 **[设计方]**。原始 JSONL 不经留出过滤，其余几项不属于"实验结果"。README 列出这些没放进来的东西。

### 4.5 项目包

```
diagri-<项目短名>/
├── README.md        项目名、导出时间、导出人（化名）、包含的轮次（各自的状态和标签）、
│                    没包含的轮次及原因
├── round-1/ …       每一轮的内容和 §4.4 一样（每轮各带一份 README.md）
└── round-3/ …
```

- 跳过不可导出的轮次，不因为它们而拒绝整个项目。项目 README 列出每个被跳过的轮次和原因（用 §4.2 的 reason，翻成所选语言）。
- 每一轮单独判断留出保护和大小上限。另设一个整包大小上限（默认 1 GB）：超过就拒绝，reason 为 `export_too_large`，并提示改为逐轮导出 **[设计方]**。

### 4.6 前端

- 新建一个公共组件 `exportButton(ctx, {scope: "round"|"project", id, ready, reason, compact})`，放在 `web/workbench/` 下。它负责：
  - 不可导出时置灰，旁边显示原因文字（不只是悬停提示，手机上也能看到）；
  - 点击后用 `fetch` 取回 blob，从 `Content-Disposition` 读出文件名，再用 `URL.createObjectURL` 加 `<a download>` 触发下载；
  - 下载期间按钮显示"正在打包…"，不能重复点；
  - 失败时用现有的 `errorParts` 显示带 code 的错误。

  选 `fetch` 而不用普通链接，是为了让出错时停在页面上显示错误，而不是跳到一页 JSON **[设计方]**。
- 放置位置 **[设计方，用户已同意多处]**：
  - 项目页 `pageHead` 右侧：「⤓ 导出整个项目」；
  - 项目页轮次表加最后一列：紧凑的 ⤓ 图标按钮，导出该轮；
  - 轮次页 `pageHead` 右侧：「⤓ 导出本轮结果」。
- 中英文文案同时加，所用语言就是控制台当前语言，下载时作为 `lang` 参数传给服务器。

```
项目页  番茄 VPD 试验                         [⤓ 导出整个项目]
        轮次
         第 1 轮  已交付   方案 v2   2026-11-20     [⤓]
         第 2 轮  分析中   方案 v2   2026-11-26     [⤓]
         第 3 轮  阶段运行中 方案 v3 2026-11-27     [⤓]（灰）快照尚未冻结
轮次页  第 1 轮                               [⤓ 导出本轮结果]
```

### 4.7 文档

- wiki 中英两版都要改：
  - `API-Reference`：两个新路由，以及 `export` 字段；
  - `Run-a-Research-Round`：在第 8 步之后加"导出结果"；
  - `Data-Archive-and-Traceability` 的"Export formats"表加一行；
  - `Training-Dataset-Export`：说明网页导出和命令行导出的区别，以及 `spreadsheet/` 目录。
- `Denial-Codes-and-Events`：补上新增的 reason。

## 5. 验证

- **Python**：
  - 路由权限：无权读的项目和轮次被拒；两条新路由都在 `READ_RULES` 里；
  - §4.2 的每种拒绝各自触发，reason 正确；
  - zip 的目录结构，覆盖这些情况：有报告和没报告，报告摘要不符（不放 `report/`，导出照样成功），多阶段轮次（每个快照一个子目录），一个快照被 `build_dataset` 拒绝（其余照样导出）；
  - 新的运行写下了 `stdout.txt` 和 `stderr.txt`，旧的运行没有这两个文件时 README 写明原因；
  - `report.json` 的摘要等于档案里记录的值；
  - `data/` 和 `export-dataset` 对同一快照逐字节相同（`croissant.json` 里的许可证和创建者两个字段除外）；
  - 留出兜底：在测试里绕过登记检查，直接造出一个覆盖快照里已有结果的留出，导出被拒绝，reason 为 `export_holdout_conflict`；
  - `spreadsheet/` 里 `=1+1` 被加了引号，`-3.5` 没被改；
  - 作物分类不完整时，表格照样导出、不放 `croissant.json`；
  - 项目包跳过未完成的轮次，README 列出原因；
  - 超过整包上限时拒绝；
  - 打包中途抛异常，返回错误，不返回 200。
- **事件循环不被阻塞**：导出进行中，另一个请求（例如 `/wb/me`）照常及时返回。
- **前端**：按钮在 ready 为真和为假两种情况下的显示和原因文案；下载出错时显示 code；中英文文案键齐全（现有的 i18n 键完整性测试会覆盖）。
- **真实浏览器**：用模拟轮次（`growbridge simulate`，或测试夹具）跑到 `delivered`，在三处各点一次，打开 zip 检查，`spreadsheet/` 用 Excel 或 LibreOffice 打开。这一步要有人在有界面的机器上做。

## 6. 留给实现者

- 怎么找出"这一轮各阶段冻结的全部快照"：按阶段的 `experiment_id` 和时间窗去档案里匹配，或者另外记下阶段和快照的对应关系，二选一；前提是不收其他轮次的快照。
- 两个大小上限（200 MB 和 1 GB）的配置项名称和位置，按 `config.py` 现有风格起。
- 把 `build_dataset` 拆成"表格"和"Croissant"两部分的具体切法，前提是命令行的行为和输出不变。
- `report.md` 的排版细节，以及各 README 模板的具体措辞。
- 新 reason（`export_not_ready`、`export_holdout_conflict`、`export_too_large`）的注册方式和 `params`，按 `denial_codes.py` 现有写法来。
