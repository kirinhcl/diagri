# DiAGRI Orca 式多 Bot 工作台 Web App + PWA 前端架构与交互设计

**日期：** 2026-12-28 · **状态：** 待负责人体验原型后拍板 · **分支：** `docs/ui-multibot-webapp-prototype`  
**交互原型：** [`docs/ui-prototypes/orca-multi-bot-workbench/index.html`](../../ui-prototypes/orca-multi-bot-workbench/index.html)（单文件零外部依赖，可直接双击或浏览器打开体验）

---

## 1. 背景与现有工作台调研结论

在设计下一代多培养箱、多 Bot 协同工作台之前，先对现有 `src/growbridge/web/workbench/` 与 `src/growbridge/workbench/` 进行了完整代码调研，核心现状如下：

### 1.1 路由、静态资源与安全头（`src/growbridge/api.py`, `web/workbench/router.js`）
- FastAPI 在 `/assets` 挂载静态目录 `src/growbridge/web/`，在 `/workbench` 返回单页入口 `workbench.html`。
- 前端采用**零构建原生 ES Modules**（`<script type="module" src="/assets/workbench/main.js">`），使用自研轻量化 DOM 工具 `ui/dom.js`（`h`, `svg`, `clear`）与 SVG 图表模块 `ui/chart.js`，无外部 CDN 或第三方框架依赖。
- 路由采用 Hash 模式（`#/`、`#/environment`、`#/projects/:id`、`#/rounds/:id`、`#/stages/:id`、`#/alerts`、`#/evidence`、`#/catalog`、`#/rulebook`、`#/compute`、`#/safety`、`#/greenhouses`、`#/admin`、`#/guide/:id`）。
- 响应安全头非常严格：`Cache-Control: no-store`、`X-Frame-Options: DENY`，以及严格 CSP：
  `default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'`。
  正式接入后端时，前端**禁止内联脚本、内联 `style=""` 属性与外部 CDN**（动态样式统一通过 CSSOM 或 CSS 变量实现）。

### 1.2 鉴权、入口区分与多用户隔离（`workbench/api.py`, `workbench/auth.py`, `workbench/scope.py`, `workbench/greenhouses.py`）
- **会话与 CSRF**：所有工作台 API 挂载在 `/wb` 前缀下，使用 `HttpOnly + SameSite=Strict` 的 `growbridge_operator` Cookie（8 小时有效，Overlay 远程入口启用 `Secure`），所有非只读请求校验 `Origin` 与 `Host` 同源且必须携带 `x-growbridge-ui: 1` 请求头。
- **双入口与分级认证**：服务端自动判定 `Entry.LAN`（实验室现场局域网，可执行现场设备写操作）与 `Entry.OVERLAY`（远程加密隧道入口）；敏感操作（批准运行单、接管/恢复阶段、开启自主模式、锁定培养箱）需要 `fresh` 依赖（`POST /wb/reauth`，300 秒内二次确认），前端 `api.js` 已封装 `reauth_required` 自动弹窗重试机制与 `singleFlight` 防重入保护。
- **多用户隔离**：`GET /wb/me` 返回 `multi_user`、`role`、`greenhouses`（当前用户锁定的培养箱列表）；`GreenhouseLocks` 与 `Access` 保证普通研究者仅能看见自己锁定的培养箱、自己的项目/阶段/告警，他人的资源在 API 层表现为与不存在完全不可区分（`not_found`）。

### 1.3 视觉规范与现有局限（`web/tokens.css`, `workbench.css`, `main.js`）
- **视觉基因**：已有克制、耐看的植物科研仪器配色（`--bg: #f4f6ef` 实验室暖白底、`--paper: #fff`、`--ink: #172e28` 深林墨绿、`--green: #23684d` 主色、`--amber: #8d6019`、`--red: #a63d36`、`--line: #e2e8de`），支持中英双语切换（`i18n/`）。
- **面向多箱多 Bot 自主科研的三大缺口**：
  1. **缺少多 Bot 协作主视图**：当前项目页只有一个线性对话流，无法一眼看出 8 个专业 Bot 各自的状态、正在操作哪个培养箱，也无法单独追问某个专业 Bot 或触发自动转交编排。
  2. **缺少多箱并行态势与表型整合视图**：现有 `#/environment` 面向单机本地设备，缺少“左侧名下培养箱健康缩略卡 + 中栏单箱 7 维环控曲线（光/谱/温/湿/CO₂/水/土）+ 多光谱/RGB 表型捕获时间线”的一体化视图。
  3. **缺少实时推送、L2 调参可撤销治理栏与 Harness A/B 面板**：当前完全依赖 4–15 秒短轮询，没有 SSE/WebSocket 推送，也没有专门聚合 `Needs you` 待拍板决策卡、AI L2 设定值改动（含偏离标、一键撤销、人手接管收回）与 Harness/模型 A/B 评测对比的右侧治理区。

---

## 2. 总体架构：Orca 式三栏多 Bot Web App + PWA

### 2.1 设计原则
1. **科研仪器感优先于聊天玩具感**：数据采用等宽数字（`tabular-nums`），曲线保留网格线与运行单目标参考线，状态与权限边界清晰可见，默认采用 DiAGRI 实验室浅色主题，同时提供暗室观察友好的深色实验室主题。
2. **安全边界不可穿透（延续 DiAGRI 核心红线）**：
   - 聊天框中的文字**永远不构成**正式批准或硬件指令；所有批准、L2 撤销、人手接管、Harness 切换必须通过带显式确认（及必要时 `reauth`）的专用交互卡片调用 `/wb` 写接口。
   - **文献证据 Bot 严格隔离**：其读取外部网页生成的文本不得直接进入 Orchestrator 或任何具备写权限 Bot 的上下文；从文献窗口转交编排时仅传递用户原话。
   - **人手接管绝对优先**：任何培养箱一旦点击“人手接管收回（L0）”，服务端与前端立即冻结该箱全部 AI L2 自动调参写入，直到操作员显式“交还 AI 运行”。
3. **渐进演进、不推倒重来**：前端作为新版工作台壳层（可挂载在 `/workbench` 或 `/app` 灰度切换），复用现有 `/wb/*` 鉴权、多用户锁定、证据卡、规则手册与归档导出能力，并新增面向多 Bot、多箱遥测与 Harness 的实时接口。

### 2.2 三栏信息架构总览

```text
┌──────────────────────────────────────────────────────────────────────────────────────────┐
│ Top Bar: DiAGRI Lab · 入口状态 (LAN 现场 / OVERLAY 远程) · 实时链路 (SSE) · 明/暗 · 语言 │
├──────────────────────────┬────────────────────────────────────┬──────────────────────────┤
│ 左栏 Left Rail (276px)   │ 中栏 Main Stage (1fr)              │ 右栏 Governance (348px)  │
│                          │                                    │                          │
│ 1. 用户与实验项目切换器  │ [模式 A: 选中 Orchestrator(默认)] │ 1. Needs you 待拍板决策  │
│    · 用户 A (2箱隔离视图)│   - 全局实验进度总览(多箱阶段/预算)│    - 运行单批准/偏离确认 │
│    · 用户 B (4箱隔离视图)│   - 主对话流 + 派活/转交/汇总卡    │    - 同意/驳回/转问编排  │
│                          │                                    │                          │
│ 2. Orchestrator (置顶)   │ [模式 B: 选中任意专业 Bot]         │ 2. AI 设定值改动记录     │
│    · 默认主入口 + 活跃数 │   - 零 Token 实时状态卡            │    - L2 档位标识         │
│                          │   - 实时工作流汇报(可折叠工具链)   │    - 协议偏离标          │
│ 3. 8 个专业 Bot 列表     │   - 定向对话(追问/转交编排/L2微调) │    - 一键撤销(回滚设定值)│
│    · 状态点(运行/等待/新)│                                    │    - 人手接管收回按钮    │
│    · 关联 Chamber 徽标   │ [模式 C: 选中某个 Chamber]         │                          │
│                          │   - 7维环控曲线(光/谱/温/湿/CO2/   │ 3. Harness / 模型与 A/B  │
│ 4. 名下 Chamber 健康卡   │     水/土) + 计划线与偏离带        │    - 实时切换 Harness/LLM│
│    · 温/湿/VPD/PPFD/水土 │   - 多光谱(NDVI/PRI/Chl) & RGB     │    - A/B 评测指标对比面板│
│    · L2 自动 / 人工接管  │     表型捕获时间线与帧对比         │    - 应用胜出方案        │
└──────────────────────────┴────────────────────────────────────┴──────────────────────────┘
```

### 2.3 响应式断点与移动端 PWA 布局
| 屏幕宽度 | 布局形态 | 交互适配 |
| --- | --- | --- |
| `>= 1360px`（桌面宽屏） | 完整三栏并行显示（左 `276px` · 中 `1fr` · 右 `348px`） | 右栏支持顶部标签切换“治理总览 / 仅待拍板 / 仅调参记录 / Harness A/B” |
| `1024px – 1359px`（笔记本） | 左栏 `248px` + 中栏 `1fr` + 右栏可折叠抽屉（默认展开 `320px`） | 顶部提供右栏折叠开关，避免中栏曲线被挤压 |
| `768px – 1023px`（平板） | 左栏抽屉 + 中栏主视图 + 右栏抽屉 | 顶部快捷徽标一键呼出 Bot 列表或 `Needs you` 抽屉 |
| `< 768px`（手机 PWA） | 底部 4 Tab 导航（`编排/Bot`、`培养箱`、`待拍板`、`调参/评测`） | 针对实验室巡检单手操作优化，支持下拉刷新与离线只读横幅 |

---

## 3. 各栏详细交互与领域规范

### 3.1 左栏：多用户隔离、Orchestrator、8 个专业 Bot 与名下 Chamber 缩略卡

#### A. 用户与实验项目切换（多用户隔离）
- **生产行为**：由服务端 `GET /wb/me` 决定当前操作员身份与名下锁定培养箱集合（`greenhouses`），前端仅展示该用户有权访问的项目、培养箱与 Bot 实例；多项目研究者可在下拉菜单中切换自己名下的项目。
- **原型与演示隔离对比**：原型内置可交互切换的两个隔离视角，直观呈现多用户多箱隔离：
  - **用户 A（林博士）· 2 箱隔离视图**：项目「番茄苗期光温互作与气孔导度调控（Round 3）」，名下仅可见 `CH-01（对照）`、`CH-02（高温高光胁迫）`。
  - **用户 B（陈博士）· 4 箱隔离视图**：项目「银桦光周期与多光谱表型动态对照（Round 2）」，名下仅可见 `CH-03（16h 长日照）`、`CH-04（12h 中日照）`、`CH-05（8h 短日照）`、`CH-06（远红光补充）`。
- 切换用户/项目时，左栏 Bot 徽标与培养箱卡片、中栏会话/曲线、右栏待拍板卡片与调参记录全部严格隔离刷新，并清除旧草稿状态（沿用现有 `drafts.js` 的 `handOver` 规则）。

#### B. Orchestrator（置顶默认主入口）
- 永远固定在 Bot 列表最上方，登录或切换项目后默认选中。
- 显示综合运行态、当前并发委派数（如 `3 个 Bot 协作中`）与未读汇总提示。

#### C. 8 个专业 Bot 列表与职责边界
在 DiAGRI 原有 4 个专业模型角色（`planner`、`researcher`、`auditor`、`literature`）基础上，面向多箱闭环自主科研扩展为 **8 个专业 Bot**，每个条目包含：**状态点**（`running` 运行中脉冲绿 / `waiting` 等待中琥珀 / `new_report` 有新汇报青蓝 / `attention` 需关注红 / `idle` 空闲灰）、**角色名**、**当前一句话摘要**及**关联 Chamber 徽标**：

| # | Bot ID | 名称 | 核心职责 | 聊天与权限边界 |
| --- | --- | --- | --- | --- |
| 1 | `planner` | 实验规划 Bot | 协议校验、运行单起草、处理因子与样本量核对 | 聊天只读；跨箱/改协议自动转交 Orchestrator |
| 2 | `climate` | 环控光谱 Bot | 光强 PPFD、光谱 R:B:FR、温度、RH/VPD、CO₂ 的 L2 闭环微调 | 支持追问；**L2 授权包络内可直接微调设定值**（写入可撤销记录）；越界或跨箱转交编排 |
| 3 | `phenotyper` | 多光谱表型 Bot | 定时 RGB / 多光谱（NDVI、PRI、Chl-a、Fv/Fm）捕获与冠层分割 | 只读分析与即时重算指标；触发额外拍照计划时转交编排 |
| 4 | `literature` | 文献证据 Bot | 学术检索、证据卡提取、引文与冲突检查 | **网页内容严格隔离**；转交编排仅转发用户原话 |
| 5 | `researcher` | 统计分析 Bot | 数据快照冻结、验证性/探索性统计检验与计算任务 | 只读解释分析结果；变更终点或开新轮次转交编排 |
| 6 | `auditor` | 合规监察 Bot | 每日与阶段末核对运行单与实测记录、标注协议偏离 | 严格只读（系统按阶段自动调度，不可由聊天直接重跑） |
| 7 | `irrigation` | 水肥基质 Bot | 基质含水率/EC/pH/土温监测、蒸腾估算与安全联锁内灌溉调度 | **L2 授权内微调灌溉频次/脉宽**（严守 `max_pump_seconds` 与联锁）；越界转交编排 |
| 8 | `diagnostics` | 异常诊断 Bot | 传感器漂移检测、通道失配诊断、断电恢复巡检与硬件健康评估 | 只读诊断与告警归因；硬件测试/恢复确认生成 `Needs you` 卡片 |

#### D. 名下 Chamber 实时健康缩略卡
- 列出当前用户锁定的每一台培养箱（用户 A 为 2 张卡，用户 B 为 4 张卡）。
- 每张缩略卡以紧凑仪器风格显示：箱号与处理标签、健康灯（正常 / 轻度偏离 / 告警）、控制权标签（`L2 自动` / `人工接管`）、以及 4 项核心瞬时值（温度 `°C`、VPD `kPa`、PPFD `µmol/m²/s`、基质含水 `%`）。
- 点击任意缩略卡，中栏立即切换至该培养箱的完整环控曲线与表型时间线视图。

---

### 3.2 中栏：三种上下文工作区

#### 模式 A：选中 Orchestrator（主对话 + 全局实验进度总览）
- **顶部全局实验进度总览**：
  - 当前项目轮次、活跃阶段分布进度条（覆盖名下所有培养箱，可一键跳转至任意培养箱）；
  - 自主模式等级（如 `L2 有界自主`）、剩余模型调用预算（calls / $）与今日 AI 调参统计；
  - 实时协作拓扑条：展示当前正在执行或有新汇报的 Bot 胶囊，点击直达对应 Bot 窗口。
- **主对话区**：
  - 呈现用户指令、Orchestrator 汇总回复、结构化**派活卡片**（`已派发 → 环控光谱 Bot · CH-02`）、**跨窗转交卡片**（`来自 实验规划 Bot 转交`）及**阶段/任务完成汇报卡**。
  - 输入框支持指定关联培养箱或全部培养箱，底部常驻安全提示：“对话消息不构成运行单批准或物理设备控制指令。”

#### 模式 B：选中任意专业 Bot（状态卡 + 实时工作流汇报 + 定向对话）
- **零 Token 实时状态卡（由服务端状态机直接生成，模型离线或预算耗尽仍可见）**：
  - 当前状态（`working` / `waiting` / `queued` / `idle` / `interrupted` / `off`）、正在执行的任务与已运行耗时、最近一步工具调用、排队数/待处理数、绑定 Chamber 集合、以及当前权限档位（`只读分析` / `L2 有界调参` / `网页隔离只读`）。
- **实时工作流汇报流**：
  - 按时间顺序展示该 Bot 正在推进或近期完成的工作流节点、可折叠的工具调用记录（沿用现有 `conversation.js` 的工具分组折叠设计，但升级为结构化科研卡片，附关键指标与耗时）。
- **定向对话（三类交互路由）**：
  1. **直接追问**：就其当前监测值、统计结论、异常原因或文献依据提问，走只读聊天通道（不阻塞干活队列，不中断长任务）。
  2. **跨箱改计划 / 修改协议自动转交 Orchestrator**：当用户在任意专业 Bot 窗口提出跨培养箱协调、修改实验协议或新增阶段目标时，Bot 明确提示权限边界并调用 `hand_to_orchestrator` 自动生成**转交卡**（仅附带用户原话，保证防注入），实时推送至 Orchestrator 窗口并提供“跳转编排查看”按钮。
  3. **授权内直接调参（仅限 `climate` / `irrigation` 且目标箱处于 L2 模式、未被人工接管）**：用户可直接下达授权包络内的调参指令（例如“将 CH-02 午间 PPFD 从 480 微调至 440 µmol/m²/s 以压低叶温”），经安全护栏与包络校验通过后直接生效，并同步写入右栏「AI 设定值改动记录」（带 `L2` 标识、协议偏离评估与**一键撤销**按钮）。若目标箱已处于**人工接管（L0）**状态，则立即拦截并提示先交还控制权。

#### 模式 C：选中某个 Chamber（7 维环控曲线 + 多光谱与 RGB 表型捕获时间线）
- **培养箱顶栏与实测 KPI 条**：显示箱号、作物/处理、当前阶段进度、数据新鲜度（`3 秒前更新` / `数据过期告警`）、以及与右栏同步的 `L2 自动运行` / `人工接管 (L0)` 快速切换按钮。
- **完整 7 维环控曲线面板**（支持 `1h` / `6h` / `24h` / `7d` 时间窗口切换、实测曲线 + 运行单目标虚线 + 协议偏离着色带 + 通道开关状态）：
  1. **光（Light / PPFD）**：光合有效辐射 `µmol/m²/s` 与调光档位 `%`；
  2. **谱（Spectrum）**：多波段光谱配比 `R(660nm) : B(450nm) : FR(730nm) : G(530nm)` 与实时光谱分布曲线；
  3. **温（Air Temperature）**：箱内冠层气温 `°C` 与昼夜温差目标带；
  4. **湿（Humidity & VPD）**：相对湿度 `% RH` 与饱和水汽压差 `VPD (kPa)` 双指标联动；
  5. **CO₂**：二氧化碳浓度 `ppm` 与补气阀脉冲；
  6. **水（Irrigation & Transpiration）**：单次/日累计灌溉量 `mL`、水泵安全联锁状态（`max_pump_seconds` 保护）与蒸腾速率估算；
  7. **土（Substrate / Soil）**：基质含水率 `% VWC`、基质温度 `°C`、电导率 `EC (mS/cm)`。
- **多光谱与 RGB 表型捕获时间线**：
  - 横向时间轴节点（如 `Day 1` → `Day 4` → `Day 7` → `Day 10` → `Day 14 最新`），支持点击任意历史帧回看或开启双帧对比。
  - 模态切换：`RGB 顶视`、`NDVI（归一化植被指数）`、`PRI（光化学反射指数）`、`Chl-a（叶绿素分布）`、`胁迫热图`。
  - 右侧同步展示该帧定量表型指标（冠层覆盖度 `%`、NDVI 均值、PRI、Fv/Fm 估算、胁迫像素占比、与对照组差值 Δ）及“发送给多光谱表型 Bot 深入分析”快捷按钮。

---

### 3.3 右栏：治理、安全与 Harness 评测中心

右栏聚焦研究者最关心的三类高频控制面（桌面端支持“治理总览”一屏查看 + 分页签深潜）：

#### 1. `Needs you` 待拍板决策卡
- 聚合所有需要人类拍板的事项（映射并扩展现有 `/wb/inbox`）：
  - 运行单审阅与批准（带内容摘要与 `reauth` 标记）；
  - 协议偏离确认或跨箱处理变更授权；
  - 硬件恢复现场确认（标明 `仅限现场 LAN 入口`）；
  - 目录新因子提议或计算作业异常处置。
- 每张卡片提供明确操作：**批准 / 确认**、**驳回 / 保持原状**、**转问 Orchestrator**，操作后卡片即时归档并同步更新左栏徽标与 Orchestrator 审计日志。

#### 2. AI 设定值改动记录（L2 治理 + 一键撤销 + 人手接管收回）
- **顶部控制权条**：展示名下每个培养箱的当前控制模式（`L2 自动` vs `人工接管 L0`），提供单箱「**人手接管收回**」与全局「**全部紧急接管**」按钮。接管后该箱 AI 写入通道立即锁死，且提供「**交还 AI 运行**」恢复入口（生产环境均要求 `fresh` 二次验证，对应现有 `POST /wb/stages/{id}/takeover` 与 `handback`）。
- **AI 设定值改动流**：每条记录均来自服务端不可篡改审计表，包含：
  - **L2 档位标识**（如 `L2 闭环微调` / `L2 安全包络内`）；
  - **协议偏离标**（`协议内 ±0%` 绿色、`轻度偏离` 琥珀色、`接近护栏上限` 红色）；
  - 执行 Bot、目标培养箱、参数前后值（如 `PPFD 480 → 440 µmol/m²/s`）、物理/表型触发依据与时间戳；
  - **一键撤销（Revert）按钮**：点击即刻发送回滚请求恢复至旧设定值，卡片标记为「已由操作员撤销」，并反向更新中栏培养箱目标值与曲线标注（保留完整审计链路，永不物理删除记录）。

#### 3. Harness / 模型切换与 A/B 评测对比面板
- **实时 Harness 与模型配置**：
  - 允许在项目级或评测沙箱中切换 Agent Harness 版本（如 `Harness v2.4 · Safe-Loop`、`Harness v2.5-rc · Pheno-ClosedLoop`、`Harness v1.9 · Strict-L1`）及主力推理模型配置（支持按角色或预设方案切换，如 `Claude Sonnet 4.6`、`Gemini 2.5 Pro`、`GPT-5.2`、`Local Qwen-72B`）。
  - 切换时明确提示：仅对新发起的回合/任务生效，不打断已批准运行中的阶段控制逻辑。
- **A/B 评测对比视图**：
  - 支持选择两组 Harness / 模型配置（`Arm A` vs `Arm B`），基于 6 箱模拟器或历史回放基准（Model Trace Replay）并排展示核心科学评测指标：
    - 协议合规率（`%`）、环控稳态 RMSE、安全护栏拦截率（`%`）、无效/越权工具调用率（`%`）、表型目标达成度（NDVI / 生物量增益）、单轮平均成本（`$/round`）、平均决策延迟（`s`）。
  - 提供分项优胜高亮与「**将胜出方案设为项目默认**」操作（触发确认并写入配置审计）。

---

## 4. 前后端通信协议设计（REST + SSE / WebSocket）

### 4.1 现有 `/wb` REST 路由复用与增量扩展
本设计保持所有现有 `/wb/*` 语义、拒绝码（`Denial-Codes-and-Events`）与鉴权中间件不变，按“复用优先 + 增量扩展”规划接口：

| 能力域 | 复用现有 `/wb` 路由 | 计划新增 `/wb` 路由（下一阶段后端对接） |
| --- | --- | --- |
| 身份与多用户隔离 | `GET /wb/me`, `POST /wb/login`, `POST /wb/reauth`, `GET /wb/greenhouses` | `GET /wb/workspace/context`（聚合当前用户项目、名下培养箱概览与权限） |
| 多 Bot 与定向对话 | `GET /wb/projects/{id}/conversation`, `POST /wb/goals` | `GET /wb/projects/{id}/bots`, `POST /wb/projects/{id}/messages`（带 `to`, `chamber_ids`, `request_id`） |
| 多箱环控与表型 | `GET /wb/environment`, `GET /wb/stages/{id}/readings` | `GET /wb/chambers/{id}/telemetry?window=...`, `GET /wb/chambers/{id}/phenotypes?limit=...` |
| 待拍板与 L2 调参 | `GET /wb/inbox`, `POST /wb/stages/{id}/approve`, `POST /wb/stages/{id}/takeover`, `POST /wb/stages/{id}/handback`, `POST /wb/projects/{id}/autonomy` | `GET /wb/projects/{id}/setpoint-changes`, `POST /wb/setpoint-changes/{change_id}/revert`, `POST /wb/chambers/{id}/takeover` |
| Harness 与 A/B 评测 | `GET /wb/compute` | `GET /wb/harness/profiles`, `POST /wb/projects/{id}/harness`, `GET /wb/harness/ab-runs` |
| 实时事件流 | —（现有为 4–15s 短轮询） | `GET /wb/events`（SSE 主通道）, `WS /wb/ws/live`（可选高频双向升级通道） |

### 4.2 实时通信协议：SSE 为主，WebSocket 按需升级

#### 为什么首选 SSE（Server-Sent Events）作为默认实时通道？
1. **天然兼容 DiAGRI 现有鉴权与反向代理**：浏览器原生 `EventSource` 自动携带同源 `growbridge_operator` HttpOnly Cookie，与现有 `Entry.LAN` / `Entry.OVERLAY`、严格 CSP（`connect-src 'self'`）及 FastAPI `StreamingResponse` 无缝兼容。
2. **断线自动续传**：通过标准 `Last-Event-ID` 请求头与服务端单调递增 `seq` 游标，实验室 Wi-Fi 切换或手机息屏恢复后可无损补齐漏掉的 Bot 汇报与 `Needs you` 卡片，避免事件丢失。
3. **写操作仍走标准 REST `POST`**：所有状态修改（发消息、批准、撤销调参、人工接管）继续经由 `POST /wb/*`，复用 `Origin` 校验、`x-growbridge-ui: 1`、`request_id` 幂等去重与 `reauth` 弹窗，**绝不绕开 CSRF 与二次认证**。

#### 统一事件信封（SSE `id` / `event` / `data`）
连接地址：`GET /wb/events?project_id={project_id}&chambers={c1,c2}`，服务端每 20 秒发送 `: heartbeat` 注释保活；当连接断开超过 15 秒或处于受限网络时，前端自动降级回现有 5 秒短轮询并在顶栏提示「降级轮询模式」。

```json
{
  "seq": 48219,
  "type": "setpoint.changed",
  "at": 1798482105.42,
  "project_id": "proj_tomato_r3",
  "chamber_id": "CH-02",
  "payload": {
    "change_id": "sp_01JH9X...",
    "bot": "climate",
    "autonomy_tier": "L2",
    "channel": "ppfd",
    "from": 480,
    "to": 440,
    "unit": "µmol/m²/s",
    "deviation": { "level": "minor", "delta": -40, "protocol_target": 480 },
    "rationale": "冠层叶温连续 18 分钟高于目标 1.4°C，在 L2 包络内下调光强 8.3%",
    "revertible": true
  }
}
```

#### 核心事件类型目录
| 事件 `type` | 触发来源 | 前端消费位置 |
| --- | --- | --- |
| `bot.status` | 进程内运行集 / 任务板状态变更 | 左栏 Bot 状态点与摘要、中栏 Bot 零 Token 状态卡 |
| `bot.report` | Bot 工具调用、阶段汇报、完成事件 | 中栏 Bot 工作流汇报流、Orchestrator 协作拓扑 |
| `chat.message` / `chat.delta` | 用户消息落库、模型回复流式分片或最终文本 | 中栏 Orchestrator 或对应 Bot 聊天窗口 |
| `chat.handover` | 专业 Bot 调用 `hand_to_orchestrator` | 原 Bot 窗口转交条 + Orchestrator 窗口新卡片 |
| `chamber.sample` | 采集进程写入新样本（按箱节流至 2–5s/帧） | 左栏培养箱健康缩略卡、中栏 7 维环控实时曲线 |
| `chamber.phenotype` | 多光谱/RGB 相机完成新一次捕获与指标提取 | 中栏培养箱表型捕获时间线、多光谱表型 Bot 汇报 |
| `needs_you.created` / `needs_you.resolved` | 新待审运行单、偏离告警、人工决策或操作员处置 | 右栏 `Needs you` 卡片列表、顶栏与 PWA 徽标计数 |
| `setpoint.changed` / `setpoint.reverted` | L2 自动/定向调参生效或操作员点击一键撤销 | 右栏 AI 设定值改动记录、中栏培养箱目标线与实测值 |
| `chamber.takeover` / `chamber.handback` | 操作员接管或交还培养箱控制权 | 左栏缩略卡、中栏培养箱顶栏、右栏控制权条 |
| `harness.switched` / `harness.ab_updated` | Harness/模型切换或模拟器 A/B 评测进度更新 | 右栏 Harness 与 A/B 评测对比面板 |

#### WebSocket 可选升级通道（`WS /wb/ws/live`）
- 仅在以下两种高吞吐场景下按需启用，业务语义与 SSE 事件信封 100% 一致：
  1. 多箱高帧率（`<= 1s`）光谱/传感器实时波形监视或实验室大屏投屏模式；
  2. 多 Bot 并行长回答的细粒度 token 流式推送与实时取消（未来第二期支持中途停止时）。
- 鉴权方式：同源 Cookie + 握手校验 `Origin`；**所有写操作仍通过带 `x-growbridge-ui: 1` 的 HTTPS POST 完成**，WebSocket 仅承载只读订阅与客户端订阅过滤消息（`subscribe` / `unsubscribe`）。

---

## 5. PWA 清单、离线降级与通知策略

### 5.1 Web App Manifest（`/assets/workbench/manifest.webmanifest`）
- `name`: `"DiAGRI Autonomous Research Workbench"` / `short_name`: `"DiAGRI"`
- `start_url`: `"/workbench"`，`scope`: `"/workbench"`，`display`: `"standalone"`
- `theme_color`: `"#23684d"`，`background_color`: `"#f4f6ef"`
- 图标集：提供 `192x192`、`512x512` 普通与 `maskable` 植物叶脉科研徽标 PNG/SVG，支持 iOS `apple-mobile-web-app-capable` 与桌面 Chrome/Edge 一键“安装为应用”。

### 5.2 Service Worker 缓存与安全离线边界
为防止离线缓存导致科研安全事故，Service Worker（`/workbench/sw.js`）严格执行三层策略：

| 请求类型 | 缓存策略 | 安全约束 |
| --- | --- | --- |
| App Shell 静态资源（HTML/CSS/JS/图标） | `Stale-While-Revalidate`（带版本号清单） | 首次打开即可离线秒开框架；升级后提示「有新版本，点击刷新」 |
| 只读视图快照（最近一次项目/培养箱状态/曲线摘要） | `Network-First`（5s 超时回退 IndexedDB/Cache） | 离线展示时强制叠加顶部琥珀色「离线只读模式 · 数据截至 HH:MM」横幅，并禁用全部写操作按钮 |
| 所有 `/wb/*` 写操作、鉴权 `/wb/login` `/wb/reauth`、设备控制、SSE 流 | **严格 `Network-Only`（永不缓存、永不离线排队重放）** | **核心安全不变量**：绝不允许离线队列在网络恢复后自动补发批准、调参或接管指令，避免过时决策伤害在研植物 |

### 5.3 Web Push 与分层告警通知策略
- 采用标准 Web Push（VAPID 公钥由服务端生成，`POST /wb/push/subscribe` 绑定到当前操作员与允许的培养箱范围，登出时立即注销订阅，避免共享平板跨用户泄露通知）。
- **四级通知路由**：
  1. **Critical（立即强推送 + 声音/震动）**：水泵联锁异常、断电恢复待确认、超安全阈值告警。
  2. **Action Required（即时推送，可静默聚合）**：新的 `Needs you` 待拍板决策卡、协议偏离超限告警。
  3. **Digest（仅应用内红点，不打扰系统通知）**：专业 Bot 新汇报、L2 协议内微调完成、A/B 评测跑完。
  4. **Deep Link**：点击系统通知直接唤起 PWA 并定位至对应 Hash 路由（如 `#/chambers/CH-02` 或 `#/needs-you/ny_01`）。

---

## 6. 第二阶段：Tauri 桌面 App 零重写封装路径

为满足实验室工作站常驻桌面的需求，前端架构在第一阶段就为 **Tauri v2** 预留零重写封装能力：同一套 Web App 构建产物可直接运行在浏览器、PWA 与 Tauri 桌面壳中，**业务组件零分支重写**。

### 6.1 平台能力适配层（`platform.js`）
所有与运行环境相关的能力收口在单一接口层，按 `Boolean(window.__TAURI_INTERNALS__)` 自动切换实现：

| 能力 | Web / PWA 实现 | Tauri v2 桌面壳实现 |
| --- | --- | --- |
| 服务器发现与入口切换 | 当前页面 Origin | 内置 `mDNS / Zeroconf` 自动发现实验室局域网 `Entry.LAN` 主机，并支持多服务器书签与 `Entry.OVERLAY` 远程切换 |
| 会话与凭据保护 | 浏览器 HttpOnly Cookie + Passkey | 系统钥匙串（macOS Keychain / Windows Credential Manager）保存服务器配置与离线加密锁，仍沿用 `/wb` 会话认证 |
| 系统托盘与常驻状态 | 浏览器标签页标题徽标 | 顶部菜单栏/托盘图标实时显示名下培养箱健康灯、`Needs you` 计数及一键“紧急接管”快捷入口 |
| 桌面通知 | Web Push / Notification API | 原生 OS 通知（`tauri-plugin-notification`），不依赖浏览器保持前台 |
| 多屏与大屏投屏 | 新标签页 | 原生多窗口分离（可将某培养箱 7 维曲线或 6 箱总览独立拖至实验室副屏常驻展示） |
| 离线归档导出 | 浏览器下载 ZIP | 原生保存对话框 + 本地科研目录同步（复用 `/wb/export` 签名导出包） |

### 6.2 封装工程结构与安全边界
```text
desktop/                       # 第二阶段新增，零侵入现有 src/growbridge/web/
├── src-tauri/
│   ├── tauri.conf.json        # 指向同一前端静态产物，严格配置 CSP 与 capabilities
│   ├── capabilities/
│   │   └── workbench.json     # 最小权限原则：仅允许 notification/tray/window/dialog
│   └── src/
│       └── main.rs            # mDNS 发现、托盘状态轮询、安全深链路由
```
- **安全边界**：Tauri 侧**不开放任意 Shell 执行或本地直连硬件串口**；全部设备控制与审批依然经过 DiAGRI FastAPI 服务端校验（包括 `Entry.LAN` 判定、`GreenhouseLocks` 隔离与硬件安全联锁），确保桌面端不会引入新的攻击面。

---

## 7. 原型交付与负责人体验清单

配套高保真离线交互原型位于 [`docs/ui-prototypes/orca-multi-bot-workbench/index.html`](../../ui-prototypes/orca-multi-bot-workbench/index.html)，无需后端服务与外网即可直接在浏览器双击打开体验。建议负责人重点体验以下 7 条端到端联动路径：

1. **多用户隔离切换**：在左栏顶部切换「用户 A · 林博士（2 箱）」与「用户 B · 陈博士（4 箱）」，观察项目、8 Bot 状态与徽标、培养箱卡片、待拍板队列与调参记录的完整隔离。
2. **Orchestrator 主入口与全局进度**：默认进入 Orchestrator，查看名下多箱进度与预算，在输入框发送消息体验实时编排回复与派活联动。
3. **8 个专业 Bot 状态卡与定向交互**：依次点击不同专业 Bot（如 `环控光谱 Bot`、`文献证据 Bot`、`多光谱表型 Bot`、`合规监察 Bot`），体验：① 零 Token 状态卡与可折叠工作流汇报；② 触发“跨箱改计划”自动转交 Orchestrator；③ 在 `环控光谱 Bot` 或 `水肥基质 Bot` 中发起 L2 授权内直接调参并联动右栏。
4. **培养箱 7 维环控曲线与表型时间线**：点击左栏任意培养箱缩略卡，切换 `1h / 6h / 24h / 7d` 窗口查看光/谱/温/湿/CO₂/水/土 7 维曲线与计划参考线；在下方切换不同生长天数的多光谱（NDVI / PRI / Chl-a）与 RGB 表型预览。
5. **`Needs you` 待拍板决策联动**：在右栏对决策卡点击「批准/确认」或「驳回」或「转问编排」，观察徽标计数、任务状态与编排日志同步变化。
6. **AI 设定值改动一键撤销与人手接管**：在右栏点击某条 L2 改动记录的「一键撤销」，观察设定值回滚与培养箱数据联动；点击「人手接管收回」将某箱切至 `L0 人工接管`，再到对应 Bot 尝试 L2 调参验证写入拦截保护。
7. **Harness / 模型切换与 A/B 评测对比**：切换右栏「Harness A/B」面板，对比不同 Harness/模型组合在协议合规率、环控误差、安全护栏、成本与表型增益上的表现，并体验一键应用配置与明/暗主题切换。

---

## 8. 下一阶段正式对接拆解（待确认后启动）

原型体验确认后，建议按 3 个独立可验证的 PR 推进正式工程落地：
1. **PR 1 · 实时事件总线与多箱/多 Bot 读接口**：后端新增 `GET /wb/events`（SSE）与多 Bot/多箱聚合读路由，前端搭起三栏壳层与状态管理（保持旧路由可访问）。
2. **PR 2 · 7 维环控曲线、多光谱表型时间线与 L2 调参治理**：对接实时遥测与表型图像接口、实现 `Needs you` 卡片与 L2 设定值撤销/人手接管闭环（接入现有 `reauth`）。
3. **PR 3 · Harness A/B 面板、PWA 清单与离线只读策略**：补齐 `manifest.webmanifest`、Service Worker 严格离线安全边界与 Harness 评测接口；确认后启动 Tauri v2 桌面封装分支。
