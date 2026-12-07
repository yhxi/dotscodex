# DotsandCodex

自用项目，把小D和 Codex 接到同一个微信机器人。

## 用法

- 普通消息交给小D。
- `/codex 查看 README` 交给 Codex，结果回到微信。
- `/定时 3分钟 提醒我休息` 创建一次性预约。

## 运行

在 Linux 上运行 `python3 prepare.py` 准备环境。服务配置在 [systemd](systemd/)。
