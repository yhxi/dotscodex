# DotsandCodex

自用项目，把小D和 Codex 接到同一个微信机器人。

## 用法

- 普通消息交给小D。
- `/codex 查看 README` 交给 Codex，结果回到微信。
- `/定时 3分钟 提醒我休息` 创建一次性预约。
- `/任务` 查进度，`/任务 结果 编号` 取回文字结果，`/任务 取消 编号` 取消排队任务。
- `/codex 只读 检查项目` 用于巡检。有写入需求时，可以先发 `/codex 预览 修改 README`，再用返回的编号确认应用。

## 运行

在 Linux 上运行 `python3 prepare.py` 准备环境。服务配置在 [systemd](systemd/)。

完整命令、安装步骤和回滚说明见[服务端使用与部署](DEPLOYMENT.md)。

## 鸿蒙客户端

[鸿蒙客户端安装与部署](README.mobile.md) · [下载发布包](https://github.com/yhxi/dotscodex/releases)
