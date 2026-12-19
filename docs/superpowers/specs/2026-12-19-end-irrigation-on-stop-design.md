# serve 停止时经控制服务结束正在进行的浇水（设计）

**日期：** 2026-12-19 · **状态：** 团队设计（T-0181） · **分支：** `fix/end-irrigation-on-stop`（从 `origin/main` dae44925 开）

## 为什么

`serve` 停止时（SIGTERM、SIGINT，或第二个信号强制退出），关机钩子会等正在进行的浇水关泵，然后才关桥接。但现在关泵跑在调用方的协程里：`ControlService._run_cycle` 的 `finally`。工作台 `/irrigation` 路由直接 `await control.irrigate`，请求经过 `api.py` 的 `@app.middleware("http")`（Starlette `BaseHTTPMiddleware`）。这层中间件在 anyio 任务组的子任务里跑端点，请求任务被取消一次，anyio 会把取消反复送进子任务，直到它退出，所以取消会再次落进 `_run_cycle` 的 `finally`。结果是关泵（写入、回读、重试）被截断，联锁被置上，`irrigating()` 变成 false，钩子不再等，桥接关闭，泵可能还开着，只剩边缘端的关泵保护兜底。uvicorn 在 5 秒优雅超时后自己发出的取消就会触发这个问题，与 Python 版本无关。设备面板的浇水用了 `asyncio.shield`，取消到不了它，但它会把泵开满整段时长，所以一次长于 12 秒关机钩子的浇水，关泵要等到桥接关闭之后。PR #128 的做法是强制退出时取消请求，本设计取代它：停止时不取消任何东西，而是经控制服务结束浇水；同时让每次泵的运行跑在控制服务自己的任务里，调用方的取消永远到不了关泵那一步。

## 用户和设备看到的变化

- **停止信号一到，浇水就结束。** 收到第一个停止信号时（第二个强制信号也一样），控制服务结束正在进行的那次浇水，无论它来自工作台、设备面板、运行单还是自动浇水。泵由这次浇水自己的任务正常关掉，回读确认，最多试两次，在桥接关闭之前完成。记录是 `partial`：`ran_seconds` 是实测的开泵时长，`ended_early_code` 为 `serve_stopping`。
- **停止开始后不再开泵。** 之后调用 `irrigate` 会被拒绝，拒绝原因为 `serve_stopping`（类别 `unsettled`，与 `still_starting` 并列），不建 intent，也不写设备。一次已经接受、但还没写下开泵指令的浇水会被作废（`VOID`，`error_code` `void_cycle_ended`，参数 `end_code`），泵不开。开泵指令已在路上的那次，回读后立刻结束保持，紧接着关泵。`startup()` 会清掉这个停止状态。
- **调用方取消，等于结束这次浇水，但不会打断关泵。** `irrigate` 在控制服务自己的任务里跑 `_run_cycle`，调用方用 `asyncio.shield` 等它。调用方被取消时（浏览器断开、uvicorn 超时、自动浇水停止、执行器取消），服务同步地结束这次浇水（`ended_early_code` `request_cancelled`；开泵前被取消则按上一条作废），然后立即把 `CancelledError` 抛回调用方。这个处理里不能有任何 `await`，anyio 反复送来的取消因此没有地方落下。关泵在运行任务里照常完成。`irrigating()` 一直保持 true，直到关泵结束、边缘端保护收好为止。现有行为不变的部分：结束请求和保持超时在同一轮事件循环里相遇时，超时优先，算完整运行；关泵仍在 `_run_cycle` 的 `finally` 里跑；交接、联锁和关泵指令各自读自己的记录。
- **日志。** 运行任务若以异常结束而没有调用方取走结果，就由完成回调记一条错误日志，不会出现 "Task exception was never retrieved"。钩子失败和超时时的日志文字不变。

模型角色对这些都没有新的入口：结束浇水只发生在停止流程和调用方取消时，符合 [Control and safety model](../../wiki/en/Control-and-Safety-Model.md)。

## 接口

- `ControlService.close_for_stop() -> None`（同步，可重复调用）：置停止状态，并以 `serve_stopping` 结束已接受或正在进行的浇水。不取消任何任务，不等待。
- `async ControlService.irrigation_ended() -> None`：等当前那次运行的任务结束，没有运行时立即返回。等待者被取消不会影响运行任务（用 `asyncio.wait`，不用 `wait_for`）。
- 两者都加进 `ports.ControlPort`；`sim/control.py` 的 `FakeControl` / `WritingFakeControl` 实现它们，并记下调用。
- 运行任务由服务持有强引用（例如 `_cycle_task`），完成后清空。每次运行一个结束标记：可以在 `irrigate` 接受时就建好 `asyncio.Event`，交给 `_run_cycle`，开泵前在闸门内检查它；接受这次运行时还要再查一次停止状态（`guard.arm` 期间可能有停止插进来）。
- `cli.py`：`HoldsStopSignals.handle_exit` 多一个 `on_stop` 回调，每个信号都经 `loop.call_soon_threadsafe(on_stop)` 调度一次，绝不在信号处理函数里直接调用服务。`_serve_listeners` 把它传下去；`_serve_auto_research` 传入 `runtime.control.close_for_stop`。uvicorn 自己的 `handle_exit` 照旧调用，第二个信号仍能强制退出。
- `runtime_auto.before_bridge_closes`：`close()` 第一步先调 `runtime.control.close_for_stop()`，覆盖没有信号的停止和只走 lifespan 的路径。然后照旧取消 ticker、`stop_auto`，最后 `await runtime.control.irrigation_ended()`，或者保留现有的 `irrigating()` 轮询，两者取一即可。整体仍受 `SHUTDOWN_HOOK_SECONDS` 限制，顺序不变：排空监听、钩子、关桥接、停 runtime、重新抛出信号。
- `AutoIrrigation.stop`：`gather` 了被取消的任务之后，先 `await self._control.irrigation_ended()`，再检查 `interlocked()`。否则在新模型下，它会在关泵结束前就看联锁，漏掉那次补发的关泵。其余在取消 `irrigate` 之后立刻读泵状态的调用方（`irrigation_run.py`、`workflow/device_test.py`、`workflow/hand_control.py`）由开发者逐一核对，需要时同样先等，并在 PR 里列出核对结果。

## 预计改动的文件（开发者的 claims）

- `src/growbridge/control/service.py`。若超过 800 行（`test_control_service_size`），把运行任务的管理移到新文件 `src/growbridge/control/pump_runs.py`
- `src/growbridge/control/refusals.py`（`serve_stopping`）
- `src/growbridge/codes.py`（`task_end`：`serve_stopping`、`request_cancelled`；作废码 `void_cycle_ended`）
- `src/growbridge/web/workbench/i18n/messages.en.js`、`messages.zh.js`、`denials.en.js`、`denials.zh.js`
- `tests/web/fixtures/message-codes.json`、`tests/web/fixtures/known-codes.json`
- `src/growbridge/ports.py`、`src/growbridge/sim/control.py`
- `src/growbridge/runtime_auto.py`、`src/growbridge/auto_irrigation.py`、`src/growbridge/cli.py`
- 核对后需要改的：`src/growbridge/irrigation_run.py`、`src/growbridge/workflow/device_test.py`、`src/growbridge/workflow/hand_control.py`
- `tests/control/test_control_end_on_stop.py`（新）、`tests/control/test_control_pump_state.py`、`tests/control/test_control_message_codes.py`、`tests/control/test_fake_control_port.py`
- `tests/test_auto_irrigation.py`、`tests/test_api_shutdown.py`、`tests/test_cli_listeners_shutdown.py`
- `tests/test_serve_signals.py`、`tests/serve_signal_child.py`
- `docs/wiki/en/` 和 `docs/wiki/zh-CN/` 下的 `Manual-Takeover-and-Irrigation.md`（浇水等待那一段：停止会结束它，关泵在桥接关闭前完成）、`Control-and-Safety-Model.md`（自动浇水一条：停止会结束任何泵运行，不只自动的）、`Denial-Codes-and-Events.md`（如果它列出了这些码）
- `changelog.d/fix-end-irrigation-on-stop.md`

## 测试计划（先写测试，用模拟器）

控制层（`tests/control/`，复用 conftest 的模拟 AC5 和 FakeClock，只用 Event 同步，不靠 sleep 计时）：
1. 浇水进行中调用 `close_for_stop()`：保持立即结束，关泵写入并被确认，记录为 `partial` 加 `serve_stopping`，不置联锁，`irrigating()` 在关泵确认之后才变成 false。
2. 关泵写入被挂住（模拟器的 send 等一个 Event）时连续多次取消调用方（模拟 anyio 反复送取消，至少三次，跨不同的循环轮）：调用方得到 `CancelledError`；放开 Event 后关泵被确认，不置联锁，记录为 `request_cancelled`。改写现有的 `test_cancelled_irrigation_does_not_latch_irrigating`：取消后 `irrigating()` 仍为 true，关泵完成后才变成 false，联锁不置。
3. 开泵写入之前（还在等闸门）就停止或取消：泵从未写开，记录 `VOID` 加 `void_cycle_ended`，边缘端保护释放（`keep=False`）。
4. `close_for_stop()` 之后 `irrigate` 得到 `serve_stopping`，没有 intent，没有写入；`startup()` 之后又能浇水。
5. 结束请求和超时在同一轮相遇：超时优先（现有测试保持绿）。
6. `irrigation_ended()` 的等待者被取消，运行任务不受影响。

`tests/test_auto_irrigation.py`：停止时关泵未被确认，`stop` 先等运行结束，再走补发关泵。

serve 子进程（`tests/test_serve_signals.py`）：`serve_signal_child.py` 加一个 `--irrigation` 模式，用真实的 `ControlService` 接模拟器（照 conftest 的建法），关泵写入会等待一段时间（介于子进程里调短的 `cli.GRACEFUL_SHUTDOWN_SECONDS` 和 `SHUTDOWN_HOOK_SECONDS` 之间），确认时记 "pump off confirmed"。两条路由都要经过 app 的 http 中间件：一条直接 `await control.irrigate`，一条用 `asyncio.shield`；浇水 60 秒。测试分别是：SIGTERM；SIGINT 加排空期间的第二个 SIGINT（强制）；带 shield 的路由。每种情况都检查 "pump off confirmed" 在 "bridge stopped" 之前，退出状态是该信号，记录码为 `serve_stopping`。调短的优雅超时会让 uvicorn 在关泵进行中取消请求，正好复现原来的问题。PR #128 分支上那个会等待的关泵替身可以拿来用，但它“强制退出时取消请求”的部分不要。

3.11：只用 `asyncio.shield`、`asyncio.wait`、`asyncio.timeout`（已有），不用 `wait_for`；CI 的 3.11 和 3.13 都跑上面的测试，本地至少用 3.11 环境跑一遍控制层和子进程测试。

## 不涵盖

- 桥接本身挂死、关泵在 `SHUTDOWN_HOOK_SECONDS` 内完不成的情况：仍只记日志，交给边缘端保护。
- 第三个信号直接结束进程（现有行为）。
- 进程被 SIGKILL 或断电：属于停电恢复。
- 写到真实设备或部署。

## 决定

1. 停止时经控制服务结束浇水，不靠取消请求；取代 PR #128。
2. 每次泵运行跑在控制服务自己的任务里，调用方用 shield 等；调用方取消等于同步结束这次浇水，然后立刻重新抛出取消，绝不等关泵。
3. 新的 `task_end` 码 `serve_stopping`、`request_cancelled`，作废码 `void_cycle_ended`（参数 `end_code`），拒绝原因 `serve_stopping`（类别 `unsettled`）。
4. 停止开始后拒绝新的浇水；开泵指令写出前就被结束的运行作废，泵不开；`startup()` 清掉停止状态。
5. 停止触发点有两个：信号处理（经 `call_soon_threadsafe` 调度，每个信号一次，可重复）和关机钩子的第一步。
6. `irrigating()` 在关泵和边缘端保护收好之前一直为 true；需要读取停止后泵状态的调用方先 `await irrigation_ended()`。
7. 设备面板的 `shield` 保留，作用不变。
