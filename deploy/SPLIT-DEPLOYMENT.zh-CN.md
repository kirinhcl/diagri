# 树莓派蓝牙 + RTX3090 DiAGRI 服务

目标路径：AC5 → 树莓派蓝牙 → 加密 SSH 通道 → RTX3090 上的 DiAGRI、SQLite 和工作台。
Mac 只负责首次安装，以后关机不会影响采集。树莓派需要一直留在 AC5 蓝牙范围内，两台
Linux 设备需要供电、联网，RTX3090 主机需要保持唤醒。此部署不需要 GPU 推理，3090
可以继续用于其他任务。

## 从 Mac 安装

在正常的 macOS 终端运行，安装程序会交互式请求 SSH 和 sudo 密码，代码中不保存密码：

```sh
python3 scripts/deploy_split.py \
  --pi <pi-user>@<pi-host> --server <server-user>@<server-host> --admin <operator-name>
```

安装前退出手机 Spider Farmer App 和 Mac 上正在占用 AC5 的蓝牙程序。首次连接核对 SSH
主机指纹。安装需要两台 Linux 提供 Python、apt，以及对应用户的 sudo 权限。系统默认
Python 低于 3.11 时，安装程序会通过独立的 uv 引导环境下载 Python 3.12，保存在部署
目录中，不修改系统 Python；这一步需要能够访问 PyPI 和 Python 下载源。

程序会：

1. 检查 Mac 到两台设备、RTX3090 到树莓派的 SSH 通路。如果 eduroam 的客户端隔离阻止
   设备互联，需要先换用可互联的网络或覆盖网络地址，再用新地址运行安装。
2. 将本项目代码安装到树莓派 `~/diagri-edge` 和台式机 `~/diagri-server`，使用各自的 Python
   虚拟环境。只发送源代码，不复制 Mac 上的令牌、设备抓包、数据库或 `.env`。
3. 在树莓派扫描 `SF-GGS-PS5`。有多个同名设备时停止；从扫描结果选定正确地址，加
   `--device AA:BB:CC:DD:EE:FF` 重新运行。
4. 为 RTX3090 生成专用 SSH 密钥。在树莓派上只授权该密钥运行 BLE 辅助程序，禁止 shell、
   端口转发、代理转发和 PTY。树莓派主机密钥通过已认证的 Mac 连接读取，再固定到服务端。
5. 在 RTX3090 配置 DiAGRI、多用户工作台及管理员 `<operator-name>`，生成独立登录口令。
   设备控制默认关闭，不创建、批准或启动实验，也不自动启用模型角色。
6. 安装并启用 systemd 用户服务 `diagri`，启用 linger，使退出 SSH 后及开机时仍能运行。
7. 仅在读到真实、未过期的 v1 AC5 数据后，输出验证成功和工作台地址。安装成功而蓝牙
   验证失败时会明确报错，并显示服务日志；不能把“服务已安装”当成“设备已连通”。

安装完成后访问 `http://<server-host>:8770/workbench`。管理员名称是 `--admin` 给出的名字，安装结束会
在终端显示初始口令。再次读取：

```sh
ssh <server-user>@<server-host> 'cat ~/.config/diagri-server/operator-secret'
```

网址使用当前局域网地址；设备换网络或 DHCP 地址变化后需更新配置。这个入口没有部署
HTTPS，不应直接暴露到公网；远程入口可以后续接覆盖网络或 HTTPS 代理。

## 运行与维护

在 RTX3090 上执行：

```sh
systemctl --user status diagri
journalctl --user -u diagri -n 100 --no-pager
systemctl --user restart diagri
~/diagri-server/.venv/bin/growbridge --config ~/.config/diagri-server/config.toml status
```

配置：`~/.config/diagri-server/config.toml`。数据库：`~/.local/share/diagri-server/`。
每六小时的 SQLite 在线备份：`~/diagri-backups/`，与数据同盘，不能抵御整盘损坏。
日志由 systemd journal 管理。上述目录都在 RTX3090 上，树莓派不保存实验数据库。

树莓派没有单独的常驻监听端口，辅助程序由 RTX3090 的服务经 SSH 启动。连接中断后服务
重试；树莓派在 EOF 或 15 秒未收到消息时清理蓝牙连接。同一个树莓派只允许一个辅助会话
持有无线连接。网络超时不算确认了硬件停止，只有收到明确断开确认才算。

停止服务及取消开机启动：

```sh
systemctl --user disable --now diagri
```

## 升级到边缘协议 2（自动灌溉与边缘关泵）

关泵守护需要边缘设备和服务器都升级：服务器按每次水泵运行向边缘设备存一条关泵指令
（`arm`），边缘设备与服务器的会话结束时自己发出。协议 1 的旧边缘设备不认识这些操作，
服务器不会向它们发送，每次水泵运行会因此被拒绝（拒绝码 `edge_guard`，消息码
`edge_guard_unavailable`），不会开泵。所以顺序是：**先升级树莓派，再升级服务器**。

1. 在树莓派上更新 `~/diagri-edge` 里的代码（用 `scripts/deploy_split.py` 重新安装，或把
   同一版本的源代码放到那里），暂时不动服务器。旧服务器不会发 `arm`、`disarm`
   和 `ack`，协议 2 的边缘设备只在 `connect` 回复里多带 `protocol`、`fired` 和
   `fired_total` 三个字段，旧服务器忽略它们。
2. 升级服务器之前，先确认树莓派上装好的是协议 2 的代码（服务器每次连接都在树莓派上新起
   一个 `python -m growbridge.remote_ble`，所以下一次连接运行的就是装好的这份）。用你自己的
   登录核对：

   ```sh
   ssh <pi-user>@<pi-host> 'grep -n "^EDGE_PROTOCOL" ~/diagri-edge/src/growbridge/remote_ble.py'
   ```

   应看到 `EDGE_PROTOCOL = 2`。
3. 再升级服务器，重启服务，核对 `systemctl --user status diagri` 和工作台。然后从服务器的
   日志确认正在运行的边缘设备讲协议 2。服务器每次连上边缘设备都记一行 INFO：

   ```sh
   journalctl --user -u diagri --no-pager | grep "Edge connected" | tail -n 3
   ```

   应看到 `Edge connected: protocol 2, <n> guard event(s) received of <m> logged`。如果看到
   `Edge connected: protocol 1, no edge pump-off guard`，边缘设备还是旧代码，每次水泵运行都会
   被拒绝并给出 `edge_guard`：回到第 1 步。一次连接最多报告最早的 200 条关泵事件（回复一行
   不超过约 32 KiB）；`<m>` 大于 `<n>` 时，剩下的在之后的连接里陆续报告。
4. 边缘设备的会话结束时（EOF、空闲 15 秒、操作出错、停止、SIGTERM 或 SIGHUP）会先发出
   已存的关泵指令，并把 `{at, request_id, sent, error}` 写入边缘设备数据目录里的
   `edge-guard.jsonl`；下一次连接时报告给服务器，服务器记为控制事件 `edge_pump_off`。
5. `auto_irrigation` 默认是 `false`，升级不会改变它。水箱加了水、浇水时长确认之后，再在
   `config.toml` 里改为 `true`（同时需要 `controls_enabled = true`），重启服务。

保证的范围：水泵靠服务器的计时停下，或在边缘设备与服务器的会话丢失时靠边缘设备的关泵停下。
它不覆盖树莓派到 AC5 的蓝牙中断，也不覆盖树莓派崩溃。

### 停服务之前先看读数是否都已归档

以下命令只读，不改任何文件（在服务器上运行，服务照常开着）：

```sh
python3 - <<'PY'
import pathlib, sqlite3
data = pathlib.Path.home() / ".local/share/diagri-server"
for name, sql in (
    ("archive.sqlite3", "SELECT device_id, cursor FROM ingest_cursor"),
    ("growbridge.sqlite3", "SELECT MIN(rowid), MAX(rowid) FROM samples"),
):
    db = sqlite3.connect(f"file:{data / name}?mode=ro", uri=True)
    print(name, db.execute(sql).fetchall())
    db.close()
PY
journalctl --user -u diagri --since -1d | grep -E "takes no readings|that waited are stored|could not be stored|were not kept"
```

- 看 `(whole file)` 一行：它应当等于 `samples` 的最大行号，或只差几行。小得多，说明有读数还没归档：先查
  `samples_waiting` 和 `tick_step` 告警，等补齐再停。比最大行号大，说明采集库换过文件：正在运行的版本
  从 PR #197 起、还没有 PR #217 时，归档已经停住，升级是安全的；有 PR #217 的版本，下一批读数存入时
  会自动改正这一行。
- 正在运行的版本早于 PR #197 时，不看这一行，改看当前设备的游标：这样的版本不写这一行。
  如果是回滚过来的，这一行还在，但不会再动，不要等它。
- 其他各行是每台设备的游标，更小没有关系。比最大行号大，只说明采集库换过文件，不妨碍升级：
  还在等的读数留在采集库里，升级后自动补进存档（收到时还没有记下归属的，不归任何实验，见下一节）。
- 日志里最后一条 `takes no readings` 之后，应当有 `that waited are stored`。没有，说明读数还在内存里等，
  这时停服务可能丢掉它们：先关掉占用 `growbridge.sqlite3` 的程序。

### 回滚服务器

升级服务器之前，先停服务并把数据目录整个复制一份，作为部署前的数据库备份
（`~/diagri-backups/` 里的定时备份会被下一次备份覆盖，不能代替它）：

```sh
systemctl --user stop diagri
cp -a ~/.local/share/diagri-server ~/diagri-predeploy-$(date +%F)
```

只换回旧代码（不动数据库）的回滚可行，前提是还没有任何运行单含自动作业（`automatic`），
也没有任何作业记录是 `not_run`：新代码只新增了表 `wf_event_arrivals`，旧代码不读它，
`wf_events` 的列和以前一样。一旦有了自动作业或 `not_run` 记录，旧代码读不懂它们，
回滚时要把上面这份部署前的数据目录和旧代码一起恢复（之后记录的数据会丢失，先导出需要的部分）。

采集库 `growbridge.sqlite3` 里新增的表 `sample_owners`（每条读数的设备和阶段）不妨碍回滚：
旧代码不读也不写它，照常存读数，并从已有的进度继续归档。旧代码运行期间收到、再次升级时还没归档的
读数，会存成设备未知、不属于任何实验。第一次升级到这个版本时也一样：先确认没有打开的
`samples_waiting` 告警再停服务，否则等着归档的读数在升级后不归任何实验。

## 后续启用模型与控制

模型需要单独的 API 凭据或另行接入推理后端。当前部署使用生产 `serve`，不是模拟器；
未配置模型时工作台、真实数据采集、人工研究流程和记录仍可运行，模型不会响应研究目标。

要使用当前 Anthropic 后端，在 RTX3090 安装额外依赖：

```sh
~/diagri-server/.venv/bin/python -m pip install -e "$HOME/diagri-server[agents]"
```

将 `ANTHROPIC_API_KEY=...` 放进 `~/.config/diagri-server/service.env`（权限 0600），在
`config.toml` 最后增加 `[roles.orchestrator]`、`[roles.planner]`、`[roles.researcher]`
角色表，按 [启用 DiAGRI](../docs/wiki/zh-CN/Enable-DiAGRI.md) 配置模型、价格及预算，
然后重启服务。不要把凭据放进仓库。

确认接线、插座映射和现场控制需求后，再将 `controls_enabled` 改为 `true`。安全配置、
运行单和阶段启动仍按工作台审批流程完成，本安装程序不代替操作员做这些审批。

## 当前验证范围

远程协议有不依赖网络/无线硬件的双端测试，覆盖数据转发、写入确认、拒绝断线后的写入、
独占、空闲断开，以及 SSH 断线不能冒充停止确认。真实树莓派蓝牙、两机连通性和后台
运行情况必须以目标设备上运行安装程序的结果为准；不能从本地测试推断已经部署成功。
