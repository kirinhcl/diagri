# 变量目录

[English](../en/Variable-Catalog.md)

这一页写给研究人员和开发者。它说明协议、测量、快照和留出集共同使用的变量名清单，以及如何修改它。

## 它是做什么的

每个被测量的量和每个处理因子都有一个标准 ID，例如 `air_temperature`。没有共享清单时，协议写 `temp`，测量写 `Temperature`，脚本又按 `air temp` 过滤，数据就无法合并。目录给每个变量一个标准 ID、一个种类（`sensor`、`manual` 或 `factor`）、物理量、单位、方法，以及在合适时的允许范围 `min` 和 `max`。

目录就是文件 [`vocab/catalog.toml`](../../../src/growbridge/vocab/catalog.toml)。运行时在启动时加载一次，并把这同一个实例交给工作流、运行单检查和留出集登记。目录损坏时，运行时不会启动。

## 只追加的规则

条目的定义字段永远不变：`id`、`kind`、`quantity`、`unit`、`method`、`min`、`max`。记在某个 ID 下的数据，含义必须永远不变。

- 要加变量，追加一个条目，并提高文件里的 `version`。
- 要改变某个变量的含义，就新增一个 ID，把旧条目标为 `deprecated = true`，并把它的 `replaced_by` 设为新 ID。
- 已弃用的 ID 只有在同一协议的更早版本声明过它时，才会在协议里被接受。

## 锁文件

[`vocab/catalog.lock.json`](../../../src/growbridge/vocab/catalog.lock.json) 让这条规则可以被检查：

- `versions` 把每个目录版本映射到发布时文件的 SHA-256。
- `entries` 把每个 ID 映射到它的定义字段的摘要。

追加之后，把新版本的摘要和新条目的摘要加进锁文件。失败的锁测试会打印出要加的确切行。定义字段被改动，或已发布版本的文件不同，同样会让这些测试失败。

## 本地条目与并入

管理员可以在运行时确认一个本地条目（目录提案）。已确认的条目存在部署的 `workflow.sqlite3` 里那份只追加的账本中，确认即生效：部署使用的目录就是打包目录加上已确认且未撤回的本地条目。训练数据集导出会在 `variables.csv` 的 `local` 列里标出它们。

本地条目可能与打包目录冲突，例如后来的发布用另一种定义加入了同一个 ID，或者别名与该 ID 相同。这时在该部署上仍以本地条目为准，冲突会作为冲突报告出来。如果本地条目和目录根本不再相容（会违反目录规则），它就被排除在目录之外，不生效。“目录”页把这两种情况都显示为冲突，写明条目是否仍生效，并在技术详情里给出两边的定义摘要。与打包目录里同名条目完全相同的本地条目视为已发布：合并时会跳过它。

要发布本地条目，在持有数据库的机器上运行 `growbridge catalog fold --vocab-dir src/growbridge/vocab`。它把还不在 `catalog.toml` 里的条目追加进去，把 `version` 加一并更新 `catalog.lock.json`，写入前先按目录和锁的规则检查结果。两个文件要么一起写入，要么都不写：任何一个写失败，两个文件都保持原样，命令输出 `catalog fold refused`。唯一的例外是 `catalog.toml` 已经换成新内容、而把它放回原样也失败了：这时提示会写明 `catalog.toml` 已替换、`catalog.lock.json` 没有替换，两者对不上；再次运行并入之前，先用 git 恢复 `catalog.toml`。ID 或别名相同但定义不同的条目会被跳过并点名，命令以退出码 1 结束。提交之前不要改已并入条目的定义字段；标签和 refs 可以改。见 [命令行参考](CLI-Reference.md)。

## 别名只是设备键

只有 sensor 条目有别名，它们就是设备自己的传感器键：`temp`、`humi`、`vpd`、`co2`、`ppfd`、`tempSoil`。别名让桥接的读数能解析到标准 ID。协议或测量必须使用标准 ID；在那里写别名会被拒绝，提示里会给出标准 ID。

## applies：设备怎么施加一个因子

`factor` 条目可以带 `applies = { channel = ..., measure = ... }`，写明由哪个设备通道（`light`、`exhaust`、`fan`、`pump`）、以什么方式施加它。有两种方式：

- `level`：通道保持在某个档位；条目的物理量要是 `level`，单位要是 `%`。
- `daily_hours`：通道每天运行若干小时；条目的物理量要是 `duration`，单位要是 `h/d`，`min` 和 `max` 必须在 0 到 24 之内。

只有 factor 条目能带 `applies`。它是定义字段：改它会改变条目的定义摘要，所以按只追加规则，已有条目不能事后加上或改动它。没有 `applies` 的条目转储和摘要都和以前完全一样。规则会报 `applies_not_factor`、`applies_quantity`、`applies_unit`、`applies_range`。

下面只是例子，不在随包目录里：

```toml
[[variable]]
id = "photoperiod"
kind = "factor"
label_en = "Photoperiod"
label_zh = "光周期"
quantity = "duration"
unit = "h/d"
min = 0
max = 24
applies = { channel = "light", measure = "daily_hours" }
```

## 本体术语

训练数据集导出（[训练数据集导出](Training-Dataset-Export.md)）可以用本体术语描述每个变量和单位。它们是目录的可选字段，不属于变量的定义，所以加上它们不会改变条目在锁文件里的摘要。

- 条目的 `refs` 是 CURIE 列表，例如 `PECO:...`。每一项的前缀必须是已知的，否则目录无法加载。已知前缀有 `PECO`、`ENVO`、`AGRO`、`PATO`、`UO`、`NCBITaxon`，以及 Crop Ontology 的各作物本体 `CO_<数字>`（[`vocab/curie.py`](../../../src/growbridge/vocab/curie.py)）。导出会把各前缀的基址写进 `croissant.json` 的 `@context`。
- `[unit_refs]` 是目录文件里的一张表。键是某个条目用到的 UCUM 单位代码，值是它对应的 Units Ontology（`UO:`）术语。目录加载时会检查这两点（[`vocab/catalog.py`](../../../src/growbridge/vocab/catalog.py)）。没有确认过术语的单位就不写。

**没有任何程序猜术语。** `refs` 和 `[unit_refs]` 在研究者逐条确认之前一直是空的。流程：

1. 在 OLS 或 AgroPortal 上为每个条目查出候选，记下 CURIE、术语标签、本体名称，以及本体版本或查询日期。手工性状用 Crop Ontology 的 variable、trait、method 和 scale；处理因子用 PECO；环境量用 ENVO 或 AGRO。
2. 研究者逐条确认；只有研究者能判断一个术语的定义和这个变量的测法是否一致。不确定的条目留空。
3. 把确认过的术语写进 `catalog.toml`，提高 `version`，并把新版本的摘要加进锁文件的 `versions`。

在此之前，导出照常列出这个变量，`mapped=false`，计入 `unmapped_variables`，`unit_uo` 列也保持为空。

目录第 2 版（2026-11-19）带上了第一批确认过的术语：`air_temperature`、`air_relative_humidity`、`co2_concentration`、`photosynthetic_photon_flux_density`、`soil_temperature` 和 `light` 有 `refs`，`Cel`、`%`、`[ppm]` 和 `umol/m2/s` 有 UO 术语。`vapour_pressure_deficit`、`canopy_area_growth`、`kPa` 和 `cm2/d` 没有，因为已知前缀里没有合适的术语。`light` 的术语 `PECO:0007224` light intensity exposure 只说明处理的类型：它的层级是灯具最大输出的百分比，不能和其他来源的光照层级相比。候选术语、出处和每条的取舍理由见 [`docs/superpowers/notes/2026-11-18-ontology-candidates.md`](../../superpowers/notes/2026-11-18-ontology-candidates.md)。

### 设计与局限

**只存 CURIE，没有本体文件。** 这些术语的用途是让导出能和其他来源的数据合并。为此只需要每个变量和单位有一个共享的全局 IRI，别的都不需要：导出不用类层级，也不做推理。所以仓库里没有任何本体文件（OWL 或其他格式），也没有代码去下载本体。目录只存 CURIE，[`vocab/curie.py`](../../../src/growbridge/vocab/curie.py) 给每个前缀一个 IRI 基址。两类基址的形式不同。六个 OBO 前缀展开为 `http://purl.obolibrary.org/obo/<PREFIX>_`，所以 `ENVO:09200001` 变成 `http://purl.obolibrary.org/obo/ENVO_09200001`。Crop Ontology 前缀展开为 `https://cropontology.org/rdf/CO_<数字>:`，所以 IRI 里保留整个 CURIE。

**为什么确认要这么严。** 带有同一个术语的两个来源会被当作同一个量，所以错的术语比没有术语更糟：它会让两个不同的量看起来是同一个。因此术语只能由研究者确认，没有合适术语的条目留空（见候选术语说明的 [Purpose](../../superpowers/notes/2026-11-18-ontology-candidates.md#purpose)）。

**术语没有固定到本体的某个发布版本。** 目录不记录本体版本，而本体以后可能改掉某个术语的标签，或把它标为废弃。每个确认过的术语是否存在、标签是否与候选术语说明一致、是否未被废弃，只在 2026-11-19 用 OLS4 查过一次；当时读的版本见 [Ontology versions used](../../superpowers/notes/2026-11-18-ontology-candidates.md#ontology-versions-used)。[`tests/vocab/test_vocab_refs.py`](../../../tests/vocab/test_vocab_refs.py) 固定的是打包目录带哪些 CURIE，不检查它们在上游的状态。下次修改目录时，以及发布数据集之前，要在 OLS 上把每个术语重新查一遍。

**有一个单位术语只在一个条件下成立。** `[unit_refs]` 映射的是单位代码，不是条目，所以用这个单位的每个条目都得到同一个术语。`umol/m2/s` 映射到 `UO:0000160`（microeinstein per square meter per second），这是光子单位；而 UCUM 的 `umol/m2/s` 可以计任何物质。只要 `photosynthetic_photon_flux_density` 仍是唯一用这个单位的条目，这个映射就是对的。在另一个条目（例如 CO2 同化速率）用上 `umol/m2/s` 之前，要重新审视它（[Decisions (2026-11-19)](../../superpowers/notes/2026-11-18-ontology-candidates.md#decisions-2026-11-19)）。

**扩大前缀列表要改代码**，不是改目录。在 `vocab/curie.py` 的 `PREFIXES` 里加上前缀和它的 IRI 基址（Crop Ontology 带编号的前缀则由那里的 `CO_` 模式匹配），在 `tests/vocab/test_vocab_refs.py` 已有测试旁边加测试，验证带新前缀的 CURIE 能加载并得到正确的基址，再把前缀加进上面的列表。之后，带新前缀的每个术语同样要经过确认。候选术语说明为这个决定保留了当前前缀之外的本体中的术语，其中包括为 `vapour_pressure_deficit` 找到的最合适的术语，即 Common Greenhouse Ontology 的 VPD：见 [Outside the allowed prefixes](../../superpowers/notes/2026-11-18-ontology-candidates.md#outside-the-allowed-prefixes)。

## 保存协议之前先声明变量

研究协议必须声明 `variables`，即目录 ID 的列表。出现以下情况时，保存会被 422 `param` 拒绝，并列出每一个问题：

- 列表为空，或同一个 ID 出现两次；
- 某个 ID 不在目录里、是别名，或已弃用且该协议更早的版本没有声明过；
- 主要终点不在已声明的变量里，或不是人工变量（它只从人工测量中分析）；
- 某个处理的因子键不是目录里的因子 ID；
- 由设备施加的因子（键是通道名，或条目带有 `applies`）的值不是数字，例如 `high`、空值，或按文字处理的 `70.0`。这样的值无法和运行单、也无法和设备的记录比较；
- 这类因子是档位，而值不是整数，例如 70.5：设备只接受整数档位。数字 70.0 算整数。每天的小时数可以是小数，例如光周期 16.5。

所以，新实验用到的变量必须先进入目录，才能保存它的协议。缺少某个人工测量变量时，可以在引导的测量缺口处或“目录”页提议一个条目；管理员确认后，它立即进入本部署的目录（见[用引导建立研究](Guided-Setup.md)）。要让所有部署都有这个条目，就把它加进随包目录（只追加、新版本、更新锁文件），比如用 `growbridge catalog fold`。

## 它在下游管什么

- **测量。** 人工测量只能使用该实验的协议所声明的变量，单位必须是该变量的单位，数值必须在范围内。见[运行一轮研究](Run-a-Research-Round.md#记录一次测量)。
- **留出集。** 结局名称通过目录解析；目录无法解析的名称按留出的结局处理。见[科研方法](Research-Methodology.md#预测模型与留出数据)。
- **训练数据集。** 导出把目录的条目、术语和单位写进 `variables.csv`（其中的 `local` 列标出只存在于本地的条目），把目录的 `version` 写进 `croissant.json`。
- **快照。** 每个数据快照包含 `catalog.json`，记录目录的 `version`、`digest`、数据用到的 `variables`，以及 `unresolved` 的名称。

## 另见

- [运行一轮研究](Run-a-Research-Round.md)
- [科研方法](Research-Methodology.md)
- [HTTP、工作台与 MCP 接口](API-Reference.md)
- [数据、档案与可追溯性](Data-Archive-and-Traceability.md)
