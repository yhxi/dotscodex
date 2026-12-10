# 微信桥使用与 VPS 部署

在一台 Linux VPS 上，用同一个微信机器人和小D聊天、接收主动通知、预约一次性任务，以及接入 Codex。

微信主动通知、一次性定时任务、`/codex` 和额度查询均已通过 VPS 实机验证。自行部署时，Codex 执行服务需要先安装并登录 Codex CLI。

| 发什么 | 怎么处理 |
| --- | --- |
| `/帮助` 或 `/help`（英文不区分大小写） | 收到微信指令速查图。图片无法准备时返回文字菜单 |
| `/help 文字` 或 `/帮助 文字` | 收到可复制的微信指令菜单 |
| 普通微信文字 | 原有 wechat2dot 私人 MCP Tunnel，交给小D |
| 微信普通聊天或单独发图片 | 沿用原有微信流程 |
| `c 给我生成一张下雪的图片` | 生成图片，以微信图片附件回传 |
| 引用或附上图片后提问 | 交给小D处理 |
| 发图后说「把这张图的背景换成雪景」或紧接着说「把22修改成200」 | 桥接为小D提供原图。小D调用图像编辑工具后，可将成图作为图片附件发回微信 |
| 收到成图后说「雪人往左一点」或「按原图重做」 | 继续修改近 30 分钟内的成图，或回到这轮编辑的原图。引用图片时优先使用所引用的图片 |
| `/定时 3分钟 给我发送今天的科技新闻汇总` | 微信确认预约，到期把任务交给小D，结果沿原微信会话回复 |
| `/定时 30分钟 c 检查项目的未提交改动` | 到期交给 Codex，结果发回微信 |
| `给我加一条自动化任务，明天上午9点执行：c 检查项目`、`以后每周一上午10点半给我发 GitHub 周榜` | 按北京时间预约单次或每周任务 |
| `/定时 列表`、`/定时 取消 任务编号` | 查看和取消待执行的预约 |
| `/定时 5分钟 给我发早报；逾期 30 分钟跳过` | 到期超过 30 分钟时记录为已过期。默认补跑，也可在任务末尾写 `；逾期补跑` |
| `/codex 看一下当前项目的 README` | 通过 VPS 上的 Codex CLI 执行，结果回到同一个微信窗口 |
| `c 看一下 README`、`c:看一下 README`、`c：看一下 README` | `/codex` 的快捷写法 |
| `/codex 新建 notes.md，记录今天的进展` | 在 VPS 项目工作区写入文件，执行结果回到原微信会话 |
| `额度`、`c 额度` 或 `/codex 还剩多少额度` | 在当前微信会话查看登录账号的 5 小时和每周已用比例、剩余比例和重置时间 |
| `/任务` 或 `/任务 任务编号` | 查看任务内容、执行状态和可识别的图片失败原因。用预约原编号查看最近 5 次触发记录 |
| `/任务 继续 任务编号` | 将已卡住且没有发送记录的单条消息重新交给小D。送达待核对的消息请先在手机确认 |
| `/任务 归档 任务编号` | 收起已中断且没有回复记录的消息。仍可按原编号查询 |
| `/任务 图片` | 查看近期改图的原图匹配、下载、成图和微信发送状态。多张候选图可直接引用其中一张再发指令 |
| `/任务 取图 任务编号` | 取回已生成、发送明确失败且仍在缓存的成图 |
| `/通知` 或 `/通知 通知编号` | 查看北京时间今日推送汇总、过期原因和单条通知详情。逾期的盘前提醒显示「已跳过」 |
| `/通知 过期` 或 `/通知 过期 2` | 查看或翻页查看今天过期与跳过的通知 |
| `/通知 周报` | 按推送系列汇总北京时间最近七天的过期与跳过原因。用单条详情查看提交和截止时间，以及发送键中记录的计划时间 |
| `/通知 取回 通知编号` | 在当前微信会话取回仍在缓存中的过期通知图片 |
| `/任务 结果 任务编号` | 取回保存的文字结果。使用重复预约的原编号时，查询最近一次已派发的任务 |
| `/任务 取消 任务编号` | 取消尚未开始的 Codex 执行。取消未来预约使用 `/定时 取消` |
| `/codex 只读 检查项目` | 使用只读沙箱，适合巡检。预约也可以用 `c 只读 ...` |
| `/codex 预览 修改 README`、`/codex 应用 预览编号` | 在独立 Git 工作区生成差异，确认后将变更应用到干净的主工作区并暂存 |
| 微信早报、午报 | 小D的定时任务调用 wechat2dot 主动通知工具，见 [简报模板](briefings.md) |

只有 wechat2dot 轮询微信。Codex 走同机 Unix 套接字，由另一 Linux 账户运行。`/codex` 默认使用 GPT-6.2 Sol、中等推理，支持读取和修改项目文件。额度查询走 Codex App Server 的 `account/rateLimits/read`，需要执行账户登录对应的 ChatGPT 账号。小D沿用原有会话、订阅和授权。项目锁定 wechat2dot 的提交，安装时在该源码上添加分流。执行服务使用仓库自己的 Go 模块构建。

项目任务由 runner 持久受理，再在后台串行执行，单次默认上限 30 分钟。可通过 `-project-timeout` 缩短时限。桥接重启后会用原任务 ID 继续查询。runner 重启时，执行状态未知的任务会标记为中断，核对工作区后可以手动提交新任务。持久记录使用 `-jobs-dir` 指定的私有目录。旧手机网关可以继续使用 `POST /codex` 的同步接口。

项目、读图、生图、额度分别限制 8、8、4、8 个待执行或运行中任务。执行服务出错或超时时会尽量列出变更文件。微信接口已接收表示接口接受发送请求，手机上的实际收取需要在微信核对。预览需要有提交记录且干净的主工作区，执行前后校验提交和工作区，差异上限 512 KiB。微信返回差异节选。

预约过期先在派发时判断。Codex 任务开跑前会再次核对截止时间。错过多期的每周任务按最早未处理的一期应用该规则，然后推进到下一个未来日期。

## 在新加坡 VPS 上安装

先准备 Linux systemd、Git、Python 3.11+、uv、Go（以本仓库的 `go.mod` 为准）与官方 Codex CLI。已有新加坡桥接的用户按以下迁移路径操作。全新绑定先参考 [wechat2dot 官方模式](https://github.com/AndreLYL/wechat2dot/blob/c7d920fc4a7db697e1ebb08b81843cdd51a4cb11/docs/GETTING_STARTED.md)。

1. 将项目放在 `/opt/DotsandCodex`，执行 `python3 prepare.py`。它构建本地 Codex 执行服务和修改后的 wechat2dot 虚拟环境。准备阶段不访问现有运行库。
2. 创建系统用户 `dotscodex` 及其独立的私有 home `/var/lib/dotscodex`，并创建系统组 `dotsandcodex`。让现有 Tunnel 的运行用户加入 `dotsandcodex` 组，**Codex 服务账户无需加入该组**。准备一个 `dotscodex` 可读写的 Git 项目（默认 `/srv/dotscodex/project`）。如果调整工作目录，同步更新 service 中的 `-workspace` 和 `ReadWritePaths`。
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

升级前记录当前发布版本、桥接和 runner 单元状态，并保留升级前的配置、程序及一份 SQLite 一致性备份。切换后先在微信确认普通聊天，然后验证主动通知、一次性预约、`/任务`、`/codex` 和图片回传。先用只读任务检查 Codex，再验收写操作。准备新版本时使用独立目录，等旧桥停稳后再切换服务。

回退时先停新桥和恢复检查，恢复旧程序、服务配置和升级前的状态备份，再启动旧服务。用一条普通微信消息确认回退成功，并检查只有一处桥接在轮询。恢复旧状态之前记录升级后的待处理任务，避免回退后手动补发已送出的通知。演练回滚时使用独立目录和状态库。

回退前核对已提交给 runner 的任务、收件游标和发送回执。仓库基线 `2382d40` 的 Codex 入队语句与新版队列表列数不兼容。回退到这一基线时，使用一致性备份；如需保留升级后的数据，先在数据库副本验证目标旧程序可以入队、执行并回传。恢复后保留新版快照和 runner 记录用于对账。

## 开发验证

如果 VPS 上的 Codex CLI 还没登录，可以先用 `python3 prepare.py --bridge-only` 准备微信桥和通知接口。这个模式只需要 Git、Python 和 uv。按上面的步骤备份和切换 Tunnel 时，在 Tunnel 服务的 `[Service]` 段设置 `Environment=DOTSANDCODEX_SOCKET=`，此时普通消息和主动通知可以先验收。Codex 套接字通过测试后，删掉这条空值配置，执行 `systemctl daemon-reload` 并重启原 Tunnel，默认使用 `/run/dotsandcodex.sock`。

```sh
python3 -m unittest discover -s tests -v
python3 prepare.py
DOTSANDCODEX_REQUIRE_BRIDGE_TESTS=1 PYTHONPATH=.upstream/wechat2dot .upstream/wechat2dot/.venv/bin/python -m unittest discover -s tests -v
go test ./...
```

第一条验证路由、结果持久化和去重。带上游依赖的运行另验证真实 SQLite 路由、微信回复队列、预约状态和通知工具路径。Go 测试使用替身 CLI 验证成功、失败和超时后的文件核对。实机登录、手机送达和小D调度在目标 VPS 上验收。

在 VPS 上用 `./dotsandcodex-bridge --config /absolute/path/bridge.json latency --summary` 统计最近 100 条记录。报告按纯文字、读图和改图等类型给出各阶段的样本数、中位数和 P90，并统计首次读取前的工具调用。微信受理时间以微信接口回执为准。
