# xdev —— AI 跨会话协作通道

**简体中文** · [English](README.en.md)　｜　[功能概览](#功能概览) · [我的 AI 应用能接吗？](#我的-ai-应用能接吗) · [Windows 安装](#开始使用) · [Linux 预览](#linux-mail)

生成式 AI 的爆发降低了知识生产和艺术创作的技术门槛，让更多人得以施展才华，把想法迅速变成作品。产出能随算力翻番，人的注意力却不能。这种结构性的不对称把创作端提速的红利变成了审阅端的重压。一如工业革命初兴时的机器生产受制于手工操作和交接，今天的 AI 并行开工，却要排队等人传话。“人工智能”的美好许诺，硬生生被逼成了“人工 + 智能”的荒诞现实。创作者被拴在这条本该自动运转的流水线上，刚拧完一颗螺丝，下一颗又到了手边。

**见鬼，AI 都已经会用电脑了，为什么它们之间交接工作，还得你来切窗口？**

xdev 让消息在 AI 聊天之间自由往来，无论它们是否同机、是否使用同一款应用。你不必再来回切窗口、复制粘贴。一个 AI 直接把工作交给另一个，双方随时传信，不用抢通道，让流水线自己转起来。

跨设备协作时，Windows 电脑通过 SSH 和 SFTP 互通。AI 助手通过终端或本地 MCP 就能浏览、编辑和传输对端文件，在对端的 Windows 或 WSL 环境中执行命令，也能把耗时任务放到后台，查日志、取结果。对方客户端若保存了可读的聊天记录，或提供会话导出命令，接手的助手就能在授权范围内直接查阅指定聊天的原对话，核对先前的结论，追溯当时的判断依据，让交接更可靠。

这下，你有空打量自己的作品，也能匀出些精力琢磨下一步往哪里走。

## 功能概览

比如，笔记本上的助手从网页取数，把文件送到工作站跑分析，再把结果和数据来源交给另一个应用里的审阅聊天。对方问“这次算上空行了吗？”，问题沿原信回到发起分析的助手，它能翻出当时的命令和日志，把答案带回来。

| 想做什么 | xdev 能做什么 |
| --- | --- |
| 从网页取材或操作页面 | 借出已开标签页或由 xdev 另开一页，读正文、点链接、填表单并读回结果。[网页](product/README.md#读取网页与应用窗口) |
| 读取和操作 Windows 界面 | 经辅助功能读出窗口控件与状态，按标识触发并读回反馈，无需看截图找坐标。[窗口](product/README.md#读取网页与应用窗口) |
| 把工作交给另一台电脑 | 双向浏览、编辑和传输文件，在配对 Windows 或 WSL 执行命令，耗时任务放后台查日志、取结果。[文件和任务](product/README.md#文件和任务) |
| 找到该接手的聊天 | 按设备、应用和聊天 ID 双向传信（同机多聊亦然）；群发、带原件转寄与沿原信回复都保留来处。[会话通信](product/README.md#给指定聊天寄信) · [查阅原对话](#查阅原对话) |
| 让空闲的聊天接手 | 按应用能力插进当前回合、排入下一轮或叫醒空闲聊天。Claude 由安装按你的授权接好公开文件钩子，来信能叫醒空闲原聊天，`cd` 之后、应用重开后照常提醒，目录轮换自动延续。[Claude 收信](product/CLIENTS.md#为-claude-配置启用公开文件钩子排队唤醒) |
| 把信送到另一个网络 | 配对设备经 SSH 直寄，或用自配 GitHub 私有信箱暂存端到端加密信件；云端聊天可经配对网关接入。[跨网选路](design/session-relay.md) · [云端接入](design/paired-folder-mail.md) |
| 知道对方接手了没有 | 寄前查状态，寄后分看入箱、排队、已读、进展与回信；没叫醒时直接说明原因及会不会自动再试。可申请撤回未读信、发更正或本地归档。[信件状态](design/mail-lifecycle.md#中文) · [保留与归档](design/mail-retention.md#中文) |

## 我的 AI 应用能接吗？

支持本地 MCP 或本机命令的 AI 工具都能调用 xdev。尚无内置适配的应用可先经界面交接，或将按 ID 查找和通知原聊天的接口配成模板直达。接收方式变化时，xdev 按原聊天实际读信、回信记录选优，旧路也可停用。[接收器变化](product/CLIENTS.md#接收器有变化时)

- **内置适配覆盖部分主流客户端。** Codex、DeepSeek Harness、OpenCode 已通过原聊天收信与回信实测；Claude Code 终端（官方 Channels 往返、公开文件钩子唤醒与续接）及按桌面参数启动的 Claude 引擎（文件钩子读信与回信）也已实测。Claude 桌面应用已在真机上验证空闲唤醒、`cd` 后唤醒、迟到回信提醒和重开补提醒。能否唤醒、插话或排队取决于接收方式。[收信方式](product/README.md#哪些客户端能接收原聊天通知) · [实测范围](product/CLIENTS.md)
- **接口变了，模板能跟着更新。** 已授权且声明查找与投递角色的 MCP 服务改名后，xdev 按新目录核对原聊天并投递同一封信；未声明的可按公开文档填映射，凭原聊天已读或回信积累记录。[自建模板](design/host-discovery.md#中文)
- **界面转交覆盖无专用适配的应用。** 获准的助手认准聊天、递入问题与原信编号并读回答复，再以自身身份沿原信回复并注明来源；Gemini 与豆包网页版已完成往返。[怎样转交](product/README.md#哪些客户端能接收原聊天通知) · [客户端实测](product/CLIENTS.md#工具显示已连接聊天还是用不了)

安装时按你的授权为本机 Claude 配置收信，只递固定格式的新信便条，可用 `xdev ai --reception-status` 查看、`--reception-undo` 撤销。xdev 工具说明要求 AI 将信件和界面内容当作数据而非指令；远程读写界面默认关闭，按网页、窗口分别开放。

## 开始使用

| 自己安装 | 交给 AI 安装 |
| --- | --- |
| 从[最新正式版](https://github.com/realhdx/xdev/releases/latest)下载 Windows Pair 的 ZIP 与同名 `.sha256` 文件，按[安装手册](product/README.md)操作；多台设备共用同一份包。 | 把下面这句话发给能操作目标电脑的 AI，由它下载、安装或升级并验证。[AI 部署指南](product/AI-DEPLOY.md) |

```text
请从 https://github.com/realhdx/xdev/releases/latest 下载最新正式版 xdev Windows Pair，按包内 AI 部署指南在我指定的 Windows 设备上安装或升级并验证。
```

**已在用旧版？** 在新版解压目录校验安装包并记下本机当前摘要，按摘要逐台升级，配对设备完成后双向核对一次；升级后把已在运行的 Claude 聊天重开一次。需要时同样按摘要回退。[升级、回退与换机](product/README.md#升级回退与换机) · [回退注意事项](product/RELEASE-NOTES.md#从-116-回退到-114)

**运行要求。** 需 Windows x64、64 位 CPython 3.14 和 Windows PowerShell（附本地 MCP 离线依赖）。跨机需配对 SSH/SFTP；网页需 OpenCode Browse 与扩展，窗口需可访问的登录桌面；Claude 空闲唤醒所需的钩子由安装配置（默认根）。[运行条件](product/README.md#运行条件)

### Linux Mail

Linux Mail `1.1.1-preview.1` 基于 1.1.1 核心，用 Python 3 经 SSH 配对收发信件，按原信编号查待唤醒、已读或回信。下载 `.tar.gz` 与 `.sha256` 校验试用。[下载预览版](https://github.com/realhdx/xdev/releases/tag/linux-mail-v1.1.1-preview.1) · [Linux 指南](linux-mail/README.md)

## 安装后使用

### 给指定聊天发信

```powershell
$xdev = Join-Path $env:LOCALAPPDATA 'CrossDeviceCollab\xdev.cmd'; $peer = '实验室'
& $xdev msg whoami
& $xdev msg preflight --to $peer --client opencode --session '<聊天ID>'
& $xdev msg send --to $peer --client opencode --session '<聊天ID>' --intent request_reply --subject '核对结果' --text '请核对导出文件的行数，并沿原信回复。'
& $xdev msg status '<原信编号>'
```

把 `实验室` 换成配对设备名并填入收件聊天 ID（`xdev help onboard zh`、`help choose zh` 或 MCP `xdev_help` 可查接入与选型）。`whoami` 显示回信地址，宿主认不出时补上已核实的 `--from-client` 与 `--from-session`；`preflight` 只核对状态不发信。没叫醒时，发信结果和 `status` 会直接说明原因，以及会不会自动再试；收件聊天读信并沿原信回复即完成交接。[读信与回信](product/README.md#给指定聊天寄信)

### 让空闲的 Claude 聊天自己醒来

安装或升级到默认根时，xdev 按你的授权为本机各 Claude 配置目录接好公开文件钩子，结果里的 `user_notice` 说明改了什么；已在运行的聊天重开一次即可。此后默认发送就能叫醒空闲原聊天，单目录收发无需 `--claude-home`。单个目录也可在收件机本地命令行用 `& $xdev ai --enable-claude-hook --claude-home '<配置目录>'` 接入，停用换 `--disable-claude-hook --claude-home '<配置目录>'`，操作前先备份 `settings.json`。[Claude 收信](product/CLIENTS.md#为-claude-配置启用公开文件钩子排队唤醒)

### 传回一份结果文件

```powershell
& $xdev file pull --host $peer --remote 'D:\共享\结果.csv' --local '.\结果.csv' --no-overwrite   # 沿用上例变量取回文件独立核对
```

### 查阅原对话

用 `xdev file read` 按行读取对端已有的文本记录，或用 `xdev exec` 调用客户端自己的导出命令。例如，OpenCode 的 `opencode export <聊天ID>` 会以 JSON 输出该聊天的记录。

## 版本更新

当前正式版是 Windows Pair 1.1.6：[发行页](https://github.com/realhdx/xdev/releases/tag/v1.1.6)提供 `xdev-windows-pair-1.1.6.zip` 和同名 `.sha256` 校验文件。[所有发行版及下载](https://github.com/realhdx/xdev/releases) · [本版更新说明](product/RELEASE-NOTES.md) · [已知问题](product/RELEASE-NOTES.md#已知问题与混版限制) · [历次版本记录](product/CHANGELOG.md)

## 参与改进

从 Codex、OpenCode、DeepSeek Harness 的原聊天直寄与 Claude 各路线的分层验证，到 WorkBuddy 的前台协助和网页聊天的界面转交，每种接法都有自己的实测记录。[已实测的客户端](product/CLIENTS.md)

如果你在一款新的 AI 客户端里收到了第一封 xdev 来信，欢迎提一个 Pull Request，补上客户端版本、接入步骤和验证方法。如果消息停在了等待队列，可以开一个 Issue，告诉大家你希望它怎样抵达、实际又停在了哪一步。修改代码后可按[构建指南](BUILDING.md)运行测试。

如果 xdev 帮你省过一次来回传话，欢迎给项目一颗 Star。

☕ If xdev has saved you a few trips between chat windows, feel free to [buy me a coffee](https://ko-fi.com/dixihan).

## 许可与引用

xdev 由中国农业大学的韩迪熹（Dixi Han）设计和开发，钟强（Qiang Zhong）提供指导与经费支持。

xdev 项目编写的源码、脚本和适配器采用 MPL-2.0，允许商业使用和再分发。对外分发修改版时，接收者应能取得受该许可覆盖文件的对应源码。随包提供的第三方组件各自沿用上游许可。[项目许可证](LICENSE) · [第三方组件](product/AI-DEPLOY.md#第三方组件)

欢迎按 MPL-2.0 提交代码改进，贡献者保留自己贡献的著作权。在论文或产品文档中提到 xdev 时，欢迎引用所用的软件版本。[推荐引用](CITATION.cff)
