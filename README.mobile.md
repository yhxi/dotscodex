# DotsCodex for HarmonyOS

原生鸿蒙手机端。底部是 Dots 和 Codex 两个标签，可以发文字、查看任务状态、打开历史和新建会话。手机使用专用口令连接 VPS，口令保存在 HarmonyOS Asset Store。交互参考 Orca 的主机连接和 T3 Code 的会话视图。

## 仓库与发布

- [`harmony/`](harmony) 是鸿蒙工程，[`mobile-server/`](mobile-server) 是手机网关和部署模板。同步到同一个 [yhxi/dotscodex](https://github.com/yhxi/dotscodex) 仓库时，将这两个目录加入现有仓库，并将所需说明合入现有 README。
- 同步源码后，只有需要推送手机更新时才新建 GitHub Release。提升 [应用清单](harmony/AppScope/app.json5) 的 `versionName` 和 `versionCode`，然后编译并上传未签名 HAP。标签和附件版本必须一致，例如标签 `app-v0.2.0` 对应 `DotsCodex-v0.2.0-unsigned.hap`。发布时选择正式版本。
- 手机在「设置 → 检查更新」筛选符合上述命名的正式版本。下载后可打开 HAP 交给签名工具，或保存到文件。覆盖安装时使用与手机上已有版本相同的签名。
- 「设置 → 内存占用」显示当前手机 App 进程的 PSS（含 SwapPSS），每 5 秒采样。退回对话或 App 退到后台时停止采样。

## 在鸿蒙设备上运行

1. 在 DevEco Studio 打开 [harmony](harmony)，使用支持 API 18 或更高版本的 HarmonyOS 工具链。工程兼容版本为 HarmonyOS 5.1.0（API 18），已用 Command Line Tools 26.0 编译。
2. 选择模拟器，或连接手机并在 **Project Structure → Signing Configs** 配置调试签名。运行 `entry` 模块。
3. 部署 VPS 服务后，在 App 的主机设置中填入 HTTPS 地址和 `MOBILE_TOKEN`。

## 在现有 VPS 上加手机入口

手机服务使用自己的 SQLite、Unix socket、Codex 进程和插件订阅。两套 runner 可以复用同一个可执行文件。独立进程避免现有 runner 忙时返回 429 导致微信任务受手机任务影响。若两个入口使用同一个 ChatGPT 账号，账号配额仍然共用。

1. 把本目录放到 `/opt/DotsCodexMobile`。将手机 runner 的 `MOBILE_CODEX_CLI` 设为实际 Codex CLI 路径。v0.3 使用 [Codex App Server](https://learn.chatgpt.com/docs/app-server) 的 stdio 接口。安装前按实际路径调整 [服务模板](mobile-server/deploy)。
2. 创建两个有同名主组的 Linux 系统用户。手机 API 用 `dotscodex-mobile`，手机 Codex 用 `dotscodex-mobile-runner`。为后者创建仅自己可访问的 `/var/lib/dotscodex-mobile-runner`（权限 `0700`）和独立项目副本 `/srv/dotscodex-mobile/project`。确保该用户可以读取项目路径和 Git 仓库，项目副本宜由该用户拥有。
3. 以手机 runner 用户完成 Codex 登录。登录和 service 使用同一个 `CODEX_HOME`。

   ```sh
   sudo -u dotscodex-mobile-runner env HOME=/var/lib/dotscodex-mobile-runner CODEX_HOME=/var/lib/dotscodex-mobile-runner/.codex /usr/local/bin/codex login --device-auth
   ```

4. 把 [口令配置模板](mobile-server/deploy/mobile.env.example) 放到 `/etc/dotscodex-mobile.env`，权限设为 `0600`。分别使用 `python3 -c 'import secrets; print(secrets.token_urlsafe(32))'` 生成两个不同的口令。Codex 可以先独立验证，Dots 配置见下一节。
5. 把 [部署目录](mobile-server/deploy) 中的三个 systemd 单元安装到 `/etc/systemd/system/`，然后启用手机入口。

   ```sh
   sudo systemctl daemon-reload
   sudo systemctl enable --now dotscodex-mobile.service
   ```

6. 在 HTTPS 反代上只转发 `/v1/` 到 `http://127.0.0.1:8765`，保留请求路径。手机访问独立域名或现有域名的该路由。手机 API 在回环地址监听，并检查 Bearer 口令。

## 把 Dots 接到手机

手机插件使用独立的私人 Tunnel，和微信插件采用不同的端点及订阅。建议将手机插件加到专门接收手机消息的 Dots 会话。请使用支持私人插件和 MCP Events 的账号与工作区。

1. 把 `DOT_MCP_KEY` 填到环境文件。将 `DOT_CALLBACK_HOSTS` 设置为实际 MCP Events 回调使用的精确 hostname。可配置多个，以空格分隔。若域名未知，在下一步尝试订阅后用 `journalctl -u dotscodex-mobile.service` 查看被拒绝的 hostname。只填写来自可信 OpenAI 环境的域名。修改环境文件后重启手机服务。
2. 运行独立的私人 Tunnel，将其 MCP 端点指向 `http://127.0.0.1:8765/mcp/<DOT_MCP_KEY>`，再把该服务添加为私人插件。将完整路径当作插件口令保存。
3. 在 Dots 中启用该插件并订阅 `mobile.message.created`。给 Dots 的订阅说明可以这样写。

   > 收到 mobile.message.created 后，结合事件中的 history 回答本次 text。用 reply_to_mobile_message 工具，将同一个 message_id 和你的回答写回手机。

4. 在 App 检查 Dots 显示已连接，发一条测试消息。网关支持签名的 webhook 校验、事件投递、超时和回写去重。手机会话存在自己的 SQLite 中，用最近几轮手机对话作为上下文。实际 Dots 仍按插件所在会话运行。

MCP 接入协议见 [OpenAI MCP Events](https://developers.openai.com/plugins/build/mcp-events)。完成真实订阅需要 VPS、私人 Tunnel 和 Dots 工作区权限。

## 验收

- 发送后消息先进入本地待发队列，主机受理后显示排队、执行或等待 Dots 回复。网络恢复后按同一任务 ID 重试。系统通知需在 App 设置开启，App 同步到任务结果后发出提醒。
- Codex 持续显示 App Server 的文本增量。停止 Codex 会结束独立的执行进程。停止已投递的 Dots 消息会停止接收该条回复。
- 附件支持 512 KB 以内的 JPEG/PNG，或 64 KB 以内的 UTF-8 文本。Dots 使用附件读取工具获取内容，已有插件需重新扫描工具。
- 在 `/etc/dotscodex-mobile-projects.env` 里可设置 `MOBILE_CODEX_PROJECTS` 为包含 `id`、`name`、`path`、`write` 的 JSON 数组。每个项目默认只读。允许写入时需要在服务配置中明确开放该项目路径，再在 App 为单条任务授权。

- 本地测试覆盖手机入口鉴权、双标签发消息、会话列表、历史、重复提交、Dot 订阅与回写，以及通过 Unix socket 调用 runner 的协议。执行 `python -m unittest discover -s mobile-server -v`。
- 在 VPS 上分别从微信发普通消息和 `/codex`，再从 App 的两个标签分别发一条。确认结果各自返回。在 App 执行 Codex 期间再发一条微信 `/codex`，核对独立 runner 生效。最后检查微信定时通知。
