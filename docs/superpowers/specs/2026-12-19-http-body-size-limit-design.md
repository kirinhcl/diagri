# HTTP 请求体大小上限（设计）

**日期：** 2026-12-19 · **状态：** 团队设计（T-0091） · **分支：** `fix/http-body-size-limit`（从 `origin/main` 6e0185ec 开）

## 为什么

`src/` 里没有任何请求体大小上限。FastAPI 应用（`api.py` 的 `create_app`）在解析 JSON 前会把整个
请求体读进内存，uvicorn 本身也不设上限。任何能连到某个入口的客户端，哪怕还没登录，都能送来任意
大的请求体，占满服务器内存，连带拖垮同一进程里的控制循环。上限要在解析之前、在认证之前生效，
而且不能靠客户端自报的 `Content-Length`。

## 用户和设备看到的变化

**一个上限，全部路由。** 查过所有写路由（`api.py` 与 `workbench/*.py` 共 73 个 POST/PUT/PATCH）：
没有一个收文件（无 `UploadFile`/`Form`），全是 JSON。最大的合法请求体是保存研究方案（`POST
/wb/protocols`）、运行单草稿和冻结分析脚本（脚本最多 20 000 字符，JSON 转义后也在 150 KB 以内）。
所以不分路由，只设一个上限，默认 **1 MiB（1 048 576 字节）**。

**可配置。** 新增设置 `max_request_body_bytes`（`Settings`，整数，默认 `1_048_576`，范围
`65_536` 到 `16_777_216`）。下限保证最小的合法请求体（关水泵、交还设备约 50 字节）永远放得进；
上限防止把它配回“不设防”。

**怎么拒绝。** 新的纯 ASGI 中间件 `BodyLimit`（新文件 `src/growbridge/body_limit.py`），只管
`scope["type"] == "http"`，websocket 与 lifespan 原样放行：

1. 请求头里有 `Content-Length` 且大于上限：不读请求体，直接拒绝。
2. 否则（没有 `Content-Length`、分块传输，或 `Content-Length` 谎报偏小）：中间件自己从 `receive`
   逐块读、边读边计数，累计一超过上限立刻停止读并拒绝；不超过时把已读完的整个请求体缓存起来，
   再以一个新的 `receive` 交给应用（先给出缓存的整体，之后的调用转给原来的 `receive`，以便应用
   仍能收到 `http.disconnect`）。
3. 拒绝时应用（路由、依赖、认证、JSON 解析）一行都没跑。

选择“先读完再交给应用”而不是在应用读的过程中抛异常：FastAPI 会把读请求体时的未知异常改成 400
“error parsing the body”，抛出式做法的状态码依赖 FastAPI 内部；先读完的做法与 FastAPI、Python
版本都无关。上限只有 1 MiB，缓存代价可以忽略（应用本来也会整个读进内存）。

**拒绝的样子。** HTTP **413**，正文是已有的编码错误格式：

```json
{"detail": "Request body is larger than 1048576 bytes", "code": "param",
 "reason": "body_too_large", "params": {"limit_bytes": 1048576}}
```

并带 `Connection: close`（客户端可能还在发送剩下的部分，不留这条连接）。现有拒绝码都不合适
（`export_too_large`、`source_too_large` 讲的是导出和文献来源），所以新加原因 `body_too_large`，
归入粗码 `param`，参数 `limit_bytes`。控制台文字：英文“请求内容超过 {limit_bytes} 字节的上限”
一类，动作句“发送更小的内容，或请管理服务器的人调高 `max_request_body_bytes`”。

**位置与顺序。** 在 `create_app` 里，`BodyLimit` 在 `TrustedHostMiddleware` **之前**加入
（Starlette 中后加的在外层），实际顺序从外到内：`browser_headers` → `TrustedHost` → `BodyLimit`
→ 路由。于是未登记的主机仍先得到原来的回答；413 也带上 `browser_headers` 的安全头。所有入口
（本机、现场、覆盖网）是同一个应用，一并生效。上限在认证之前检查：未登录或模型角色的超大请求同样
得到 413，这只说明“太大”，不透露任何对象是否存在（与“只看请求本身的检查先于可见性检查”一致）。

**安全路由。** 关水泵（`POST /wb/greenhouses/{id}/devices/pump/off`）、设备交还、阶段交还
（`/wb/stages/{id}/handback`）、`/pump` 的请求体都只有几十字节，远低于最小可配置上限 64 KiB，
所以上限永远不会挡住它们；测试里在最小上限下实际走一次关水泵来证明。中间件不读、不改任何设备
状态，也不给任何模型角色新增能力。

## 预计改动的文件（开发者的 claims）

- `src/growbridge/body_limit.py`（新）：`BodyLimit` 中间件。
- `src/growbridge/api.py`：`create_app` 中加入中间件，上限取自 `settings`。
- `src/growbridge/config.py`：`Settings.max_request_body_bytes`。
- `src/growbridge/denial_codes.py`：在“root app”一节登记 `("param", ("body_too_large", ("limit_bytes",)))`。
- `src/growbridge/web/workbench/i18n/denials.en.js`、`denials.zh.js`：`msg.denial.body_too_large` 与 `.action`。
- `tests/web/fixtures/message-codes.json`：用 `scripts/export_message_codes.py` 重新生成。
- `tests/test_api_body_limit.py`（新）。
- `docs/wiki/en/API-Reference.md`、`docs/wiki/zh-CN/API-Reference.md`：错误状态表加 413。
- `docs/wiki/en/Denial-Codes-and-Events.md`、`docs/wiki/zh-CN/Denial-Codes-and-Events.md`：`param` 一行加入 `body_too_large`。
- `docs/wiki/en/Configuration-Reference.md`、`docs/wiki/zh-CN/Configuration-Reference.md`：新设置一行。
- `changelog.d/fix-http-body-size-limit.md`：`### Fixed` 一条。

## 测试计划

先写测试（`tests/test_api_body_limit.py`，用现有的模拟设备/模拟桥建应用，同 `tests/test_dashboard.py`
的做法），每个用例都断言被拒时路由没有执行（用一个计数的探针路由，或断言档案/桥无写入）：

1. `Content-Length` 大于上限 → 413，正文 `code=param`、`reason=body_too_large`、`params.limit_bytes`，有 `Connection: close` 和 `X-Content-Type-Options`。
2. 无 `Content-Length` 的分块请求体（httpx 用生成器作 `content`）超过上限 → 413，路由未执行。
3. `Content-Length` 谎报偏小：直接以 ASGI 调用应用，手写 `scope` 与分多块的 `receive` → 413；并断言超过上限后中间件不再调用 `receive`。
4. 恰好等于上限 → 通过上限检查（路由给出它自己的回答，不是 413）；上限加 1 字节 → 413。
5. 未登录请求超大 → 413（不是 401）。
6. 安全路由：`max_request_body_bytes=65_536` 时，工作台关水泵在模拟设备上照常成功；交还路由同样不受影响。
7. 配置：低于 65 536 或高于 16 777 216 的值被 `Settings` 拒绝。
8. `tests/workbench/test_message_codes.py`、`tests/web/denials.test.mjs`、`tests/docs/` 照常通过。

不依赖 asyncio 时序或取消：中间件只是顺序地 `await receive()`，用例 3 用确定的块序列，
在 3.11 与 3.13 上行为一致，无需特殊处理。

## 不包括

- 查询串、请求头的长度（由 uvicorn/h11 自己限制）。
- 请求速率限制、慢速发送（slowloris）超时。
- 分路由的不同上限；将来若出现真正的文件上传路由，再为它单独设计。
- 树莓派边缘机：它不提供 HTTP 服务，不在本任务范围。

## 决定

1. 所有路由一个上限，默认 1 MiB；现有路由中没有收文件或大 JSON 的。
2. 上限可配置：`max_request_body_bytes`，范围 64 KiB 到 16 MiB。
3. 纯 ASGI 中间件先把请求体读完（边读边计数）再交给应用；声明的 `Content-Length` 超限时不读直接拒；不信任偏小的 `Content-Length`。
4. 拒绝为 HTTP 413，新原因 `body_too_large`（粗码 `param`，参数 `limit_bytes`），带 `Connection: close`。
5. 中间件位于 `TrustedHost` 之内、`browser_headers` 之内：未登记主机先被拒，413 带安全头；在认证之前检查。
6. 安全路由不例外处理：它们的请求体远小于最小上限，用测试证明。
