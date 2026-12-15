# 灯开着但测不到光：观察者告警（设计）

**日期：** 2026-12-01 · **状态：** 研究者已批准（2026-12-01） · **分支：** `feat/light-dark-alert`（从 `fix/light-outlet` 42175c0 起）

## 1. 意图

2026-11-23 到 12-01，灯在 50%，`sensor.ppfd` 在全部 109,688 条样本里都是 0，八天没人发现（原因是灯的插座 O1 没电，见 `2026-12-01-light-outlet-power-design.md`）。这次要让"灯应该在发光、PPFD 却一直接近 0"在几分钟内变成一条告警，不管原因是插座、调光口、灯坏了还是探头被盖住。

研究者的选择：**只告警，不暂停阶段**；做法选 **A：从已存样本判断**（见第 4 节）。

## 2. 目标、非目标、反目标

**目标**

1. 灯的实际档位 ≥ 10%，且 PPFD < 5 µmol m⁻² s⁻¹，连续 15 分钟 → 一条 critical 告警，经现有通道（Telegram）通知。
2. 告警记下黑暗从哪条样本开始（`since_at`）、当时的灯档位、这段时间 PPFD 的最高值，以及判定用的阈值，所以它可以从原始样本复算。
3. 告诉操作者查什么：灯的电源和插座、调光线插在 LIGHT 还是 LIGHT2、PPFD 探头的盖子和位置。

**非目标**

- 暂停或改动阶段；写设备。
- 灯关着 PPFD 却很高（灯该灭没灭）。
- 灯亮但偏暗（PPFD 与档位不成比例）。
- 在归档里另存"黑暗时段"表（方案 C，留到数据集导出需要时）。
- 让阈值可在安全配置里修改。

**反目标**（技术上能跑，但算失败）

- 夜里灯在 0 时告警，或者夜里把告警关掉、第二天早上再开一条新的。
- 有人短暂挡一下探头、或者调光刚从 0 往上升，就告警。
- 告警的结论没法从原始样本复算。

## 3. 约束

- 观察者从不写设备；原始样本不改。
- "灯的实际档位"必须和控制层回读（`DeviceIO.levels_from`）一样算：灯模块 `on` 时取 `level`，否则 0；打开了 `switch_light_outlet` 时，插座关着算 0，插座读不出算未知（`outlets.light_powered`）。
- 不依赖运行表：AC5 自己的定时、和不开关插座的部署（11 月那次正是这种）都要能查到。

## 4. 方案

| | 做法 | 取舍 |
|---|---|---|
| **A（选定）** | 和 `FrozenWatch` 并列的 `LightWatch`，每 5 分钟读最近的已存样本 | 重启不丢；结论可从原始样本复算；最多晚 5 分钟（黑暗开始后 15–20 分钟报） |
| B | 观察者每个 tick 用实时设备状态判断，计时放内存 | 正好 15 分钟报；重启清零，结论对不上具体样本 |
| C | A，再加归档里的"黑暗时段"追加表 | 方便以后导出时标记"处理没送到"的样本；多一张表和迁移，现在没人读它 |

A 已经满足可追溯：黑暗时段完全由原始样本和阈值决定，可以复算。C 可以以后单独做。

## 5. 设计

**每条样本分四类**（从样本的 `data.light`、`data.outlet`、`data.sensor.ppfd` 算）：

| 类 | 条件 |
|---|---|
| 未知 | PPFD 不是有限数，或灯档位未知 → 跳过，不算证据 |
| 灭 | 档位 < 10 |
| 暗 | 档位 ≥ 10 且 PPFD < 5 |
| 亮 | 档位 ≥ 10 且 PPFD ≥ 5 |

**开告警**（没有未关闭的 `light_dark` 告警时）：取最近一条"暗"或"亮"样本；若它是"暗"，往前连成一段"暗"（跳过"未知"；遇到"灭"或"亮"、或相邻两条隔了超过 10 分钟就断开）。这一段从第一条到最后一条 ≥ 15 分钟就开告警，`since_at` = 这一段的第一条。末尾的"灭"不算（15 分钟黑暗后刚好关灯，照样报）。这一段若一直连到读取窗口的最前面，就再往前最多读 24 小时，找到真正的开头。

**保持与关闭**：告警开着时，每次检查读上次检查以来的样本（至少 30 分钟，最多 24 小时）。其中只要有一条在 `since_at` 之后的"亮"样本，就关闭告警，哪怕它夹在两次检查之间，这样"自 since_at 以来最高只有 value"始终与原始样本相符；关闭之后的黑暗按开告警的规则重新计。没有这样的"亮"时，最近证据是"暗"就再报一次（计数加一，参数更新）；没有证据（夜里全是"灭"）就保持原样。所以夜里不会关，第二天灯还不亮时仍是同一条告警（按现有规则每天再问一次）。（2026-12-01 审查后修订：原文只看最近一条证据，两次检查之间短暂的"亮"会被漏掉，告警记录就与原始样本不符。）

**告警**：kind / code `light_dark`，key `light`，归设备所有（加入 `DEVICE_KINDS`），severity `critical`。params：

- `sensor`：`"ppfd"`；`value`：这一段 PPFD 的最高值；`level`：最近一条"暗"样本的档位；`since_at`：黑暗开始的样本时间
- `outlet`：开关的灯插座号（没开关时为 `null`）
- 阈值：`min_level` 10、`floor` 5、`duration_seconds` 900

检查本身出错时，像 `frozen_watch` 一样开一条 critical 的 `light_watch` 告警，下次检查跑完就关。

**文案**（en / zh）

- `light_dark`：The light is at {level} but {sensor} has read at most {value} since {since_at}. / 灯在{level}，但{sensor}自{since_at}以来最高只有{value}。
- 建议：Check that the lamp has power (its plug and the outlet it is on), that the dimmer cable is in the controller's LIGHT port, not LIGHT2, and that the PPFD probe's cover is off and the probe sits under the lamp. / 检查灯有没有电（插头和它所在的插座）、调光线是否插在控制器的 LIGHT 口而不是 LIGHT2、PPFD 探头的盖子是否取下、探头是否在灯下。
- 类别名：Light on, no PPFD / 灯开着但测不到光；`light_watch`：Light check failure / 光照检查故障，"The light check could not run." / "光照检查没能运行。"

**接线**：`build_observer` 建 `LightWatch(archive, book, 灯插座号的读取函数, clock)`；`Observer.tick` 在冻结检查之后调用它。归档加一个只读查询，返回每条样本的时间、`ppfd`、`light` 块和 `outlet` 块。

**文档**：wiki（en、zh-CN）的观察者说明、故障排查表、术语表、控制与安全模型里冻结读数那段旁边，写明触发条件、阈值、只告警不暂停、夜里不关。

## 6. 留给实现者

- 灯档位的纯函数放在 `outlets.py`（与 `light_powered` 一处），用测试保证它和 `levels_from` 对同一份样本给出同样的灯档位；`levels_from` 要不要改成调用它，看改动大小。
- 三个 `_watch_*` 的出错处理要不要合成一个辅助函数。
- `value`、`level` 等参数名在 workbench 的格式化器里已有格式；`floor`、`outlet` 不进文案，只要通过消息代码的测试。
