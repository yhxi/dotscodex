# DotsandCodex

在一台 Linux VPS 上，用同一个微信机器人和小D聊天、接收主动通知、预约一次性任务，以及接入 Codex。

微信主动通知和一次性定时任务已通过 VPS 实机验证。`/codex` 的分流和执行服务已包含在仓库中，实机启用还需要安装并登录 Codex CLI。

| 发什么 | 怎么处理 |
| --- | --- |
| 普通微信文字 | 原有 wechat2dot 私人 MCP Tunnel，交给小D |
| `/定时 3分钟 给我发送今天的科技新闻汇总` | 微信确认预约，到期把任务交给小D，结果沿原微信会话回复 |
| `/codex 看一下当前项目的 README` | 复用 WeClaw 的 Codex CLI 执行组件，回到同一个微信窗口 |
| 微信早报、午报 | 小D的定时任务调用 wechat2dot 主动通知工具，见 [简报模板](briefings.md) |

只有 wechat2dot 轮询微信。Codex 走同机 Unix 套接字和独立工作队列，由另一 Linux 账户运行。第一版的 `/codex` 是独立的文字请求，固定项目目录、只读沙箱。小D沿用原有会话、订阅和授权。项目锁定两个上游的提交，安装时获取源码并添加分流，保留上游各自的 MIT 许可证。

## 在新加坡 VPS 上安装

先准备 Linux systemd、Git、Python 3.11+、uv、Go（以 WeClaw 锁定的 go.mod 为准）与官方 Codex CLI。已有新加坡桥接的用户按以下迁移路径操作。全新绑定先参考 [wechat2dot 官方模式](https://github.com/AndreLYL/wechat2dot/blob/c7d920fc4a7db697e1ebb08b81843cdd51a4cb11/docs/GETTING_STARTED.md)。

1. 将项目放在 `/opt/DotsandCodex`，执行 `python3 prepare.py`。它构建本地 Codex 执行服务和修改后的 wechat2dot 虚拟环境。准备阶段不访问现有运行库。
2. 创建系统用户 `dotscodex` 及其独立的私有 home `/var/lib/dotscodex`，并创建系统组 `dotsandcodex`。让现有 Tunnel 的运行用户加入 `dotsandcodex` 组，**Codex 服务账户无需加入该组**。为 Codex 准备一个它可读的 Git 测试项目（默认 `/srv/dotscodex/project`）。核对 service 中的两个绝对路径。
3. 以 `dotscodex` 身份登录你的 Plus 账号。登录和 service 的 `HOME`、`CODEX_HOME` 必须一致，例如：

   ```sh
   sudo -u dotscodex env HOME=/var/lib/dotscodex CODEX_HOME=/var/lib/dotscodex/.codex /usr/local/bin/codex login --device-auth
   ```

4. 安装并启动 Codex 套接字。令牌由 Codex CLI 自己保存在它的私有 home。

   ```sh
   sudo install -m 0644 systemd/dotsandcodex-runner.* /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now dotsandcodex-runner.socket
   ```

5. 暂停新加坡旧桥的恢复检查，停止现有 Tunnel，备份它的配置、启动配置和状态库。**保留原运行用户、微信绑定、Tunnel ID、Tunnel 密钥路径和桥接配置路径。** 参照 [上游升级和回退说明](https://github.com/AndreLYL/wechat2dot/blob/c7d920fc4a7db697e1ebb08b81843cdd51a4cb11/docs/NOTIFICATIONS.md)。旧进程退出后，让原 Tunnel 配置启动以下命令，使用原 `bridge.json` 的绝对路径。若通过 systemd 管理 Tunnel，重启后该服务需拥有新增组权限；如果旧配置在单元中显式覆写了组，请相应调整。

   ```sh
   /opt/DotsandCodex/dotsandcodex-bridge --config /absolute/path/bridge.json serve
   ```

   在桥仍停止时，用原桥的运行用户启用文字主动通知，例如：

   ```sh
   /opt/DotsandCodex/dotsandcodex-bridge --config /absolute/path/bridge.json notifications --enable
   ```

6. 恢复 Tunnel 和它的开机自启。在 ChatGPT 私人插件中刷新工具，确认小D可调用 `send_weixin_notification`。在微信发送普通消息，再发 `/定时 1分钟 给我回复一条测试消息`，核对预约确认和到期回复。已部署 Codex 执行服务时，再发 `/codex 读取测试项目的 README` 验收。通知示例见 [简报模板](briefings.md)。

回退时先停新进程和恢复检查，用升级前的备份恢复到旧版本能读的状态目录，再启用旧服务。两侧不要同时轮询同一个微信绑定。

## 开发验证

如果 VPS 上的 Codex CLI 还没登录，可以先用 `python3 prepare.py --bridge-only` 准备微信桥和通知接口。这个模式只需要 Git、Python 和 uv。按上面的步骤备份和切换 Tunnel 时，在 Tunnel 服务的 `[Service]` 段设置 `Environment=DOTSANDCODEX_SOCKET=`，此时普通消息和主动通知可以先验收。Codex 套接字通过测试后，删掉这条空值配置，执行 `systemctl daemon-reload` 并重启原 Tunnel，默认使用 `/run/dotsandcodex.sock`。

```sh
python3 -m unittest discover -s tests -v
python3 prepare.py
PYTHONPATH=.upstream/wechat2dot .upstream/wechat2dot/.venv/bin/python -m unittest discover -s tests -v
```

第一条验证路由、结果持久化和去重。带上游依赖的运行另验证真实 SQLite 路由、微信回复队列以及通知工具路径。实机登录、微信送达和小D调度仍需要在新加坡联调。
