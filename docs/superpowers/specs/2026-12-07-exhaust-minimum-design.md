# 排风的控制器最低转速（设计）

**日期：** 2026-12-07 · **状态：** 研究者已批准（2026-12-07，方案 A） · **基线：** main `7d78a4e`

## 1. 起因

2026-12-07 真实帐篷彩排（生产服务器，项目"设备演示-彩排"）：运行单把灯、排风、风扇按
20-40-60-80-100 升档。灯和风扇都对上了；排风写 20，控制器回读 25，执行器报
"read-back level differs from 20"，阶段以 `external_change` 暂停，要人工接管再交回才能继续。
之后 100、80、60、40 全部回读一致。VALIDATION.md 记录过排风 25、35 回读正常。

结论：这台 AC5（SF-GGS-PS5）的排风（`blower`）在 1–24 不运行在所写的档位上，写入低于 25
的档位读回 25。

## 2. 现状

排风只有一条固定范围 0–100（`archive/models.py` `LEVEL_RANGES`、`check_level`），用在：
模型校验（定时动作、规则动作、`retained_level`）、运行单检查（`planning/validate.py`
`level_range`，读 `Capabilities.level_ranges`）、控制层范围检查（`control/rights.py`
`check_scope`）、配置里的空闲档位（`config.py` `checked_idle`）、工作台表单（`/wb/environment`
与 `/wb/capabilities` 的 `level_ranges`）、规划者工具 `get_device_capabilities`（整份
`Capabilities`）。没有任何一处知道 1–24 不会生效，所以第一个信号就是执行器回读失败。

仓库和文档里都没有真实设备 `device.blower` 配置块的副本：只知道它有 `maxSpeed`（每次写入
都被设成所写档位），不知道是否有最低转速字段、叫什么。

## 3. 方案

- **A（采用）每台设备在 config.toml 里声明：** `exhaust_min_level = 25`（默认 0 = 没有下限）。
  确定、可审计、进入能力版本号。代价：要有人写明；之后有人在厂商 App 里改了控制器的下限，
  DiAGRI 不会知道（回读仍会发现）。
- B 从控制器实时配置读取：字段未知；能力会变成实时值，审批绑定的能力版本号会随别人动厂商
  App 而变化；读失败时范围未知。
- C 从回读学习（写 20 读到 25）：拒绝。安全下限不能悄悄学出来，也不可复现。
- 不做：写入时把 20 悄悄改成 25。记录的就不再是批准的内容。

## 4. 设计（A）

1. `Settings.exhaust_min_level: int`（0..100，默认 0）。启动时拒绝排风空闲档位落在
   1..下限-1（隐含温室的 `idle` 与每个 `greenhouses[].idle`）。
2. `Capabilities.min_running_levels: dict[Channel, int]`（例如 `{"exhaust": 25}`；下限为 0 时为空）。
   只在设置了下限时进入能力摘要（键 `"min_running"`），未设置的部署版本号不变。生产设置 25 后
   版本号变一次：未开始的阶段需要重新批准；已暂停或人工接管的阶段走现有的"续批"，而运行单有
   阻断问题时续批被拒绝。
3. 运行单检查：新的阻断问题 `level_below_minimum`（参数 source_kind、source、channel、level、
   min、max），覆盖定时动作、反馈规则及其释放、照护步骤、结束动作、保护规则。0 永远是"关"。
4. 控制层：在任何内容发出之前拒绝 1..下限-1（新拒绝原因 `level_below_minimum`，粗码 `scope`），
   所以人工写入、空闲照护和执行器都不会发出控制器不会保持的档位。设备测试的"写回原样"不受
   限制：它写回的是设备自己的状态。
5. 规划者：工具说明与一行提示词：列在 min_running_levels 里的通道只能从那个档位起运行；计划
   0（关）或不低于它的档位，处理组（treatment）也一样。
6. 工作台：`/wb/capabilities` 与 `/wb/environment` 增加 `min_running_levels`；运行单、安全规则和
   阶段人工写入表单提示"排风从 25 起运行，0 为关"，并在提交前拒绝 1–24。
7. 模拟器：`SimulatedTransport` 有一个排风下限（默认 0 = 现有行为；设为 25 时，写 1–24 读回 25，
   与真实 AC5 一致）；模拟控制的能力带上下限。
8. Wiki（en 与 zh-CN）：配置参考、控制与安全模型、拒绝码与事件、故障排查手册。

## 5. 不在范围内

- 读取真实 `device.blower` 配置块（需要用户授权的服务器访问）。若之后发现有最低转速字段，
  可加启动时交叉检查，二者不一致时告警。
- 灯和风扇的下限：没有证据显示需要；结构是按通道的，以后加设置即可。
- 部署：生产在 config.toml 写 `exhaust_min_level = 25`，只在用户在场时部署。
