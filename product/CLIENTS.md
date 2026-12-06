# 在 AI 客户端中使用 xdev

[English](CLIENTS.en.md) | **简体中文**

先在目标 Windows 账户安装 xdev，再选择实际要使用的客户端。验收时打开平常工作的聊天，请它「调用 `xdev_who` 查询本机，并告诉我设备名」。看到工具返回的设备名，就确认了这个聊天能调用 xdev。[Windows 安装手册](README.md#安装与配对)

## 选择接入方式

**想请另一个已有聊天接手工作？** 同机、跨机都用 `xdev_msg`。第一次联系时，用 `whoami` 核对回信地址，用 `preflight --to 设备 --client 应用 --session 聊天ID` 检查对方。需要答复就带 `--intent request_reply` 发信，记住原信编号。

用 `status 原信编号` 看交接走到了哪一步。`pending_wake` 表示信已入箱，`queued` 表示在排队，`read` 表示原聊天已读，`replied` 表示已有对应答复。若任务只是留言，可在入箱时交付。若需要对方接手却仍待唤醒，先核对该聊天已授权的接收入口，必要时按适配器说明激活，再查同一封信。这样既能找到迟到的答复，也能避免同一件工作被派两遍。[接收方式与适配条件](README.md#接入-ai-工具)

例如，Antigravity 可在已授权的项目范围内核对原聊天。若接收器只开放了几条指定聊天，就核对目标是否在名单中。已有这条聊天的授权且任务允许延迟时，可在收件设备接通它，用 `xdev ai 原信编号 --client antigravity --session 聊天ID --queue` 投递已有信件，然后由发信方复查。Codex 的 `ai --register` 则由原聊天登记自己的接收器。[部署手册](AI-DEPLOY.md)

**让空闲聊天自己醒来。** 向指定聊天发协作信时，收件端会立即请求宿主唤醒原聊天。从 Windows Pair 1.1.2 起，若原生接收器明确暂未接纳，受支持的收件端会按原信编号安排后台补唤。双方都可以离开当前回合。接收端在 24 小时内检查原聊天和现有授权，按宿主能力恢复休眠会话，或在接收器恢复后继续原先的即时、排队或空闲投递。已接纳、已排队或结果不明时会保留记录，避免触发第二轮。GitHub 信箱通过收件方已注册的宿主订阅唤醒。Windows 使用收件账号自己的计划任务继续补唤，发信端断开 SSH 后仍可运行。需要登录桌面的客户端须等该账号登录。单纯告知、邀请和回执不进入补唤。

| 客户端 | 如何接入，以及已验证的能力 |
| --- | --- |
| 支持本地 MCP 的桌面应用、编辑器和 CLI | 从客户端的 MCP 设置添加名为 `xdev` 的本地 stdio 服务，按手册填写 Python 命令和参数。Codex CLI、Antigravity 的独立应用、IDE 和 CLI、Cursor、VS Code、Chatbox、Cherry Studio、GitHub Copilot CLI 和 Kimi Code 均有客户端列出七项工具的实测。Antigravity 三种入口共用配置，可分别打开要用的入口验收。[启动命令和参数](README.md#接入-ai-工具) · [支持配置脚本的客户端](AI-DEPLOY.md#接入客户端) |
| OpenCode、Claude Code、CodeBuddy、Gemini CLI | 按上行接入，使用客户端自带的状态命令查连接。实测入口分别为 `opencode mcp list`、`claude mcp get xdev`、`codebuddy mcp get xdev`、`gemini mcp list`。Gemini CLI 的工作区信任设置会影响工具是否启用。 |
| Claude Code 独立终端 · Channels 入站 | Windows 上以 Claude Code 2.1.336、xdev 1.1.2 和通道插件 0.1.0 实测。启用开发通道后，来信会唤醒空闲的原聊天。默认权限模式下，**无预授权时**，读信和沿原信回复各需批准一次。**在项目本地允许 `xdev_channel_msg` 后**，两步均自动完成。该规则放行全部 16 种邮箱动作，包括发新信、转发和召回。[Claude Code 通道说明](https://code.claude.com/docs/en/channels-reference) |
| Claude Code 独立终端 · 重启后续接 | 从 2.1.336 升至 2.1.337 后，测试者用 `--resume` 续接同一聊天，并再次确认启用开发通道。项目本地的消息工具规则仍然生效。聊天空闲后，新信自动唤醒它，读信和沿原信回复均无需人工干预。忙时插话及桌面内嵌 Code 的 Channels 入站仍待验证。 |
| Kimi Work | 用内置 Plugin Builder 创建个人插件，向它提供上述 Windows stdio 启动命令和参数，再到「插件 → 个人」安装。实测已在宿主内启用，按插件配置调用 `xdev_who` 成功。首次使用仍请在 Kimi 聊天里试调。个人插件由使用者创建。[Kimi 个人插件指南](https://www.kimi.com/help/plugins-and-skills/create) |
| 豆包工作及有本地技能的豆包桌面端 | 将随包的 `integrations/skills/xdev-local` 整个目录复制到当前工作区的 `agent_mode/workspace/.user_skills/`，在技能管理中查找 **Xdev Local**。实测豆包工作已列出该技能，底层通过 Windows 的 `xdev.cmd` 工作。请在支持执行本机命令的聊天中试用。[随包技能](../integrations/skills/xdev-local/SKILL.md) · [豆包技能安装说明](https://docs.volcengine.com/docs/agent-toolkit/force-skill-installation-guide?lang=zh) |

**WSL 中的助手**可通过 Windows 互操作复用同一安装及设备配对。在 Ubuntu 的 Bash 里可先执行下面这一行。Windows 安装包不会在发行版内自动创建 `xdev` 命令。

```bash
powershell.exe -NoProfile -Command '& "$env:LOCALAPPDATA\CrossDeviceCollab\xdev.cmd" who'
```

## 工具显示已连接，聊天还是用不了？

- **升级后仍显示旧工具。** 在客户端中单独重连 xdev，再让聊天调用 `xdev_who`。返回的 `_mcp_runtime.pinned_release` 和 `active_release` 应相同。此版本的七项工具包括 `xdev_surface`。若客户端使用工具允许列表，也检查该项是否被过滤。
- **Antigravity 重开窗口后仍显示旧版本。** 多个窗口可能共用后台进程。在 **MCP Servers → Reconnect** 重连 xdev，再用 `xdev_who` 核对版本及 `reload_required=false`。负责接收原聊天来信的侧车有自己的启动配置，升级步骤见[部署手册](AI-DEPLOY.md)。
- **发起调用时要求登录、选模型或授权。** 按客户端提示完成相应步骤。检查当前项目是否启用了聊天扩展和 MCP。LM Studio 通过其 API 调用已登记的 MCP 插件时，还需要 LM Studio 的访问令牌。
- **工具已加载，但读不到某个窗口控件。** `SURFACE_REMOTE_DISABLED` 表示对端未开放相应窗口权限。`truncated: true` 表示这次快照只包含部分控件。可从目标应用自身的命令或工具页核实状态。[网页与窗口读取](README.md#读取网页与应用窗口)
- **希望来信主动唤醒原聊天。** 在一对指定聊天之间寄一封带主题的测试信，确认收件聊天自己读信，并沿原信回复。需要空闲唤醒时，让收件聊天先空闲；需要忙时插话时，检查消息是否进入当前回合。Codex、DeepSeek Harness、OpenCode 及受支持的 Claude Desktop 引擎有指定聊天往返实测。WorkBuddy 有前台协助往返记录，Gemini 和豆包网页版有浏览器转交往返记录。各入口支持的投递方式见[原聊天接收器](README.md#哪些客户端能接收原聊天通知)。

## 接收器有变化时

如果原聊天迟迟没有响应，先用 `xdev msg status <原信编号>`。入箱、宿主接纳、原聊天已读和关联回信各有独立证据。看到 `receiver_check` 时，先认清报告的是本端回址还是收件端，再在对应设备运行返回的 `ai --check` 参数。检查只针对指定聊天。宿主版本、进程或原聊天的证据未取得时，结果显示 `unobserved`。不必把配置目录或完整日志发给对端。

- **临时变化**可限定在这个聊天里。默认候选策略要求三封不同原信连续获得新接纳，且覆盖至少两个聊天或接收器实例，才会更新这台设备在相同配置范围内的首选。环境切回旧配置时，原方案也能用同样的方式重新成为首选。重查旧回执不会增加次数。宿主明确接纳后，本机也可选定永久使用。
- **一次投递迟迟没有回执**时继续查原编号。只有确认此前未写入、原信仍有效且条件已修复时，才按返回参数在收件机重新核对。程序沿用原信的设备、聊天、配置与排队选择。远端回信没有更改本机策略的权限。
- **Claude** 的官方 Channels 需要目标原聊天已加载该入口，而且本信已明确允许排队。一个 CLI 聊天的成功回执不能证明另一个 Desktop 窗口已接通。**Antigravity** 的侧车可再等一个短窗口核对原记录。接纳时间仍不确定时，发送方保留原编号。
- **其他客户端**可沿用既有适配或登记有文档的原聊天接收接口。遇到新错误，先看已核实的阶段、宿主公开的接收配置与投递模式，再用一封测试信核对原聊天回执。[自建适配](../design/host-discovery.md#中文)

若官方接收器仅为备选，发信端可能只能确认它已经登记。收件端核实原聊天的配置后才能确定这封信可走哪条路。

在收件设备检查 Claude 时，若提示 `receiver_root_unverified`，表示尚未确认这个聊天使用哪份配置。这个结果无法判断聊天是否在线。若聊天由自定义启动器打开，在收件设备运行 `xdev ai --check --client claude --session 聊天ID --claude-home 配置目录`，并沿用原信的投递方式（排队时加 `--queue`）。配置目录取自该原聊天的启动设置。若启动器轮换目录，投递进程也要使用当前目录；它可通过 `XDEV_CLAUDE_HOME` 或 `CLAUDE_CONFIG_DIR` 指定。然后按原信编号复查。

Antigravity 的普通就绪查询可复用本侧车 15 秒内对同一授权聊天的成功检查；要确认当前状态可运行 `ai --check`。发信时仍按当前授权核对目标。

跨网时，已配对设备可用受验证的投递报告带回精简诊断。只承担暂存的 GitHub 邮箱先证明信已入箱。此后的网关接纳、已读或回信仍按原信编号分别核对。

**学习记录能保留多久？** 每个客户端按自己的配置范围保留一个现行首选。即使半年未使用，现行首选仍然有效。以前用过的方案最多留 3 个，自最近一次启用起 180 天内可参与回退。尚在验证的候选最多 2 个，连续 30 天没有新接纳就到期。每个范围另有 64 个有时效的单聊例外。高频客户端用满自己的额度，不会挤掉其他客户端的现行首选。

在收件设备上用 `xdev recipe list --client claude` 查看方案名、占用与上限。用 `xdev recipe retire LABEL --client claude` 将列出的旧方案排除出自动选择，`xdev recipe reopen LABEL --client claude` 允许它重新积累接纳证据。请将 `LABEL` 替换为清单里的完整名称。

AI 聊天可用 `xdev_msg` 的 `recipe-list` 操作和参数 `["--client", "claude"]` 查询同一清单，或用 `recipe-scopes` 和空参数列出本机范围。更改策略需在接收设备的本地 CLI 完成。

学习记录与信箱分别保留。每个范围最多保存 2,048 条近期证据，保留期为 180 天。适配器须把宿主已经确认过的投递标明为重放。超出保留期后，仅凭一个旧编号无法判断它是否曾出现过。容量受限只影响学习，原信的入箱、接纳和已读记录仍按各自规则保存。

这版最多为 64 个配置范围新建学习记录。旧版留下的范围会保留。满额时，用 `xdev recipe scopes` 找到已经停用的范围，核对清单后用 `xdev recipe release PRIMARY --client CLIENT --scope SCOPE` 释放它的学习记录。`PRIMARY` 填当前首选的完整名称。存在显式弃用记录或有效的单聊例外时，释放会被拒绝。

旧版缺少日期的记录从迁移时起计算宽限期。过期方案立即退出选择，在该范围下次写入时清理。SQLite 可复用释放的页，文件大小可能维持原值。配对、原信和已登记的聊天由各自的存储管理。
