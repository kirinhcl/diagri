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
