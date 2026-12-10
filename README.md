# DotsandCodex

自用项目，把小D和 Codex 接到同一个微信机器人。

## 仓库目录

| 路径 | 用途 |
| --- | --- |
| 仓库根目录 | 微信桥集成。[`prepare.py`](prepare.py) 准备上游桥接及运行环境，`wechat_*.py` 实现微信命令、定时、连续改图和通知归因，`runner*.go` 与 `codex_*.go` 提供 Codex 执行和额度查询 |
| [`assets/`](assets/) | 微信 `/help` 速查图 |
| [`systemd/`](systemd/) | VPS 上 Codex 执行服务及套接字配置 |
| [`tests/`](tests/) | 微信桥的 Python 集成测试。Go 测试和 Go 源码放在根目录 |
| [`harmony/`](harmony/) | 鸿蒙 APP 源码 |
| [`mobile-server/`](mobile-server/) | 鸿蒙 APP 的手机网关 |

微信桥从仓库根目录构建，准备脚本将锁定版本的 wechat2dot 放在本地 `.upstream/wechat2dot/`。VPS 安装目录、已有状态库的迁移与回退步骤见[微信桥使用与部署](DEPLOYMENT.md)。

## 用法

- 普通消息交给小D。
- `/codex 查看 README` 交给 Codex，结果回到微信。
- `/定时 3分钟 提醒我休息` 创建一次性预约。
- `/任务` 查进度，`/任务 结果 编号` 取回文字结果，`/任务 取消 编号` 取消排队任务。
- `/任务 图片` 查改图进度，`/任务 取图 编号` 取回发送失败、仍在缓存的成图。
- `/通知` 查今日汇总，`/通知 周报` 按推送系列看过去七天的过期原因。
- `/help` 看速查图，`/help 文字` 看可复制的命令，`额度` 查五小时和每周剩余额度。
- `/codex 只读 检查项目` 用于巡检。有写入需求时，可以先发 `/codex 预览 修改 README`，再用返回的编号确认应用。

## 运行

在 Linux 上运行 `python3 prepare.py` 准备环境。服务配置在 [systemd](systemd/)。

完整命令、安装步骤和回滚说明见[服务端使用与部署](DEPLOYMENT.md)。

## 鸿蒙客户端

[鸿蒙客户端安装与部署](README.mobile.md) · [下载发布包](https://github.com/yhxi/dotscodex/releases)
