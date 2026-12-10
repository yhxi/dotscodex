# 微信早报和午报

把下面的时间与选题按需要修改。示例为北京时间（Asia/Shanghai）每天 08:00 和 12:00。两项都由小D的定时任务调度，与 Codex 队列独立。在小D的聊天里分别配置并确认创建成功。

## 早报

> 每天北京时间 08:00 查过去 24 小时的科技新闻，挑 3–5 条，优先 AI、芯片和科技公司。用中文写一份适合在微信读的简报，首行写「科技早报」，每条写发生了什么、为何重要，并附来源链接。用我的私人 wechat2dot 插件调用 send_weixin_notification，notification_key 用 tech_morning_YYYYMMDD（计划当天的北京时间日期），expires_at 为计划当天北京时间 09:15 的 Unix 秒数。提交后查询状态。重试时沿用第一次的键、正文和截止时间。状态为 uncertain 时提醒我在手机核对，停止自动补发。通知关闭或暂停时停止发送。

微信桥根据通知首行和发送键识别早报及盘前提醒。盘前提醒用 `market_preopen_YYYYMMDD` 或在首行写「盘前提醒」，保留传入的更早截止时间，最迟在北京时间 09:30 截止。到期后记录为已过期。

同一份定期推送保持发送键的系列前缀一致。要在通知详情记录计划时间，可用 `tech_morning_at_YYYYMMDD-0800` 这类键，末尾时间为北京时间。只在新一期开始时采用这个格式，已提交的一期重试时沿用原键。通知详情会显示计划、提交和截止时间，周报可以按系列汇总。

## 午报

> 每天北京时间 12:00 查今天上午新发布的科技新闻，优先 AI、芯片和科技公司，挑 2–4 条，附来源链接。若能取得今天早报，跳过重复报道，除非出现实质更新。用我的私人 wechat2dot 插件调用 send_weixin_notification，notification_key 用 tech_noon_YYYYMMDD（计划当天的北京时间日期），expires_at 为计划时间加 2 小时的 Unix 秒数。提交后查询状态。重试时沿用第一次的键、正文和截止时间。状态为 uncertain 时提醒我在手机核对，停止自动补发。通知关闭或暂停时停止发送。

## 三分钟验收

在小D聊天里创建一个 3 分钟后的单次任务，正文为“主动通知测试 437”，通过 send_weixin_notification 发送，使用唯一的键（如 dnc_test_ 加时间戳），截止时间为计划发送时刻加 30 分钟。期间不要在微信里给机器人发新消息，用手机确认恰好收到一次。核对成功后再启用早报、午报，并另行实测隔夜送达。

微信一直没有新来信时，旧会话上下文可能失效。若状态显示 context_required，给机器人发一条消息刷新上下文。超过有效期的简报不补发；accepted 代表微信接口接收，实收以手机为准。

## 主动发送图片

先用 `stage_weixin_attachment` 暂存生成好的 PNG 或 JPEG，或用 `import_weixin_attachment` 导入可直接下载的 HTTPS 图片。把返回的 `attachment_id` 交给 `send_weixin_notification`，同时提供稳定的 `notification_key` 和绝对的 `expires_at`。只发图时可以省略 `text`。查询回执时用返回的 `notification_id`。

> 交易日北京时间 15:22 的收盘复盘，生成一张适合手机阅读的复盘图，只通过微信主动发送该图片。将图暂存为 `image` 并调用 `send_weixin_notification`，使用 `market_close_YYYYMMDD` 作为发送键，截止时间为计划时刻后两小时。重试沿用同一个附件 ID、发送键和截止时间。`uncertain` 时等待人工核对，避免重复发送。
