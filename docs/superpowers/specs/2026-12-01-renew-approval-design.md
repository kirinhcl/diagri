# 设备能力变了以后，按原运行单一键继续（设计）

**日期：** 2026-12-01 · **状态：** 草稿，待研究者批准 · **分支：** `fix/light-outlet`（接在灯插座修复之后）

## 1. 意图

研究者原话："灯是好了，但是恢复的时候好麻烦，我都不知道在哪里批准运行单，按原本的运行单恢复不就好了吗？" 选了方案 B（一键继续）。

**现状（2026-12-01 在 RTX3090 上）：** 打开 `switch_light_outlet` 后设备能力版本变了。手动接管的 stage 第一次交还时，`_check_approval` 发现原批准的能力版本不符，作废批准并拒绝（`capabilities_changed`）；之后每次都只得到 `approval_none_valid`，提示"请先批准运行单，再启动阶段"。但 `approve()` 只接受 PENDING_REVIEW 的 stage，已开始的 stage 在界面上没有任何批准入口，所以这句提示指向一个不存在的地方。`switch_run_sheet` 能给已开始的 stage 记新批准，但它是换新版运行单，没有开放给界面。

## 2. 目标、非目标、反目标

**目标**

1. 已开始的 stage（PAUSED 或 MANUAL）只因为设备能力变了而没有有效批准时，研究者点"恢复"或"交还"，在确认框里同意按原运行单继续，就能回到运行；这一步同时记一条新批准（新能力版本），写进历史。
2. 确认框说清楚发生了什么：批准之后设备能力变了，现在的灯插座情况，继续会按原运行单记新批准。
3. 没确认时，拒绝说出真实原因（设备能力变了，可按原运行单继续），不再是"请先批准运行单"。

**非目标**

- 运行单内容或版本变了的情况（那是 `switch_run_sheet`，不变）。
- recovery 编号变了的情况（另一种硬件/控制层变化，不放宽）。
- 待审 stage 的批准流程（不变）。

**反目标**

- 不经人确认就沿用旧批准。
- 绕过恢复的其他检查：水泵互锁、未结算的动作、设备状态与运行单的差异，照旧检查。
- 恢复被其他检查拒绝时留下一条新批准（新批准只随状态转换一起写入）。

## 3. 方案

| 方案 | 做法 | 取舍 |
| --- | --- | --- |
| **B（选定）** | 恢复/交还带上"按原运行单续批"的确认，在同一步里记新批准 | 一次点击；批准和控制在同一动作里，但仍需人确认、最近登录、留历史 |
| A | stage 页单独的"按原运行单重新批准"按钮，然后再恢复 | 多一步，正是研究者找不到的那一步 |
| 不放进能力版本 | 开关不影响批准 | 硬件含义变了没人确认；已作废的批准也救不回来 |

**我的决定：** 服务器预先告诉页面"这个 stage 可以按原运行单续批"，恢复/交还的确认框直接带上说明并发送续批标志；不走"先被拒、再弹框、再重发"。研究者看到的就是一次确认。

## 4. 设计

### 4.1 什么时候可以续批（`renewable`）

同时满足：

- stage 状态是 PAUSED 或 MANUAL；
- 当前没有有效批准，或有效批准的唯一问题是能力版本不符；
- 这个 stage 最后一条批准（含已作废的）和当前运行单相符：`run_sheet_digest`、`run_sheet_version`、`stage_id`、`experiment_id`、`device_id` 都相同，`recovery_number` 与现在相同，只有 `capability_version` 不同；
- 运行单没有阻断性的发现（和 `approve()` 同一检查）。

### 4.2 服务

- `WorkflowService.renewable_approval(stage_id) -> Approval | None`：满足 4.1 时返回那条旧批准，否则 `None`。读取，不写。
- `resume_stage(stage_id, actor, renew_approval=False)`、`handback(stage_id, actor, accept_as_intervention, renew_approval=False)`：
  - 没有有效批准而 `renewable` 时：`renew_approval` 为真则要求最近登录（同 `approve`），生成新批准；为假则拒绝 `capabilities_changed`（参数加 `renewable: true`），而不是 `approval_none_valid`。
  - 新批准不立刻写入：随恢复/交还的状态转换一起写（旧的作废、新的加入），转换的历史明细记 `renewed_approval: {from, to}`（新旧能力版本）。之后任何检查拒绝，都不留新批准。
  - 其余检查顺序不变。

### 4.3 接口和页面

- `POST /wb/stages/{id}/resume` 接受可选 `{renew_approval: bool}`；`/handback` 的请求体加 `renew_approval`（默认假）。
- `GET /wb/stages/{id}/run-sheet` 加 `renewable`：可续批时为 `{approved_at, capability_version_then, capability_version_now, light_power_outlet}`，否则 `null`。
- 页面：`renewable` 不为空时，"恢复"和"交还"的确认框多一行说明（"批准之后设备能力变了（现在：灯的电源插座 O1 随灯开关）。继续会按原运行单记一条新批准。"），并发送 `renew_approval: true`。"恢复"原来没有确认框，这时也要有。
- 拒绝文字：`capabilities_changed` 的处理建议改为"按原运行单继续：在恢复或交还时确认即可；运行单要改就换新版"。

### 4.4 文档

`docs/wiki` 里讲恢复/交还和批准的页面（实现时找准），以及 `Configuration-Reference` 中 `switch_light_outlet` 一行：改成"之前批准的 stage 在恢复或交还时确认，即可按原运行单继续"。

## 5. 部署

和灯插座修复同一分支，按 `deploy-e8d9bd2.sh` 的方式只更新代码（配置不变）。部署后研究者在交还时确认一次即可。22:00 前没部署好的话，研究者手动把灯设到 0。

## 6. 留给实现者

函数拆分、确认框文字的最终措辞、历史明细在页面上怎么显示（至少不报错）、测试写法。
