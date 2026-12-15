# 在 AI 客户端中使用 xdev

[English](CLIENTS.en.md) | **简体中文**

先在目标 Windows 账户安装 xdev，再选择实际要使用的客户端。验收时打开平常工作的聊天，请它「调用 `xdev_who` 查询本机，并告诉我设备名」。看到工具返回的设备名，就确认了这个聊天能调用 xdev。[Windows 安装手册](README.md#安装与配对)

## 选择接入方式

**想请另一个已有聊天接手工作？** 同机、跨机都用 `xdev_msg`。第一次联系时，用 `whoami` 核对回信地址，用 `preflight --to 设备 --client 应用 --session 聊天ID` 检查对方。需要答复就带 `--intent request_reply` 发信，记住原信编号。

用 `status 原信编号` 看交接走到了哪一步。`pending_wake` 表示信已入箱，`queued` 表示在排队，`read` 表示原聊天已读，`replied` 表示已有对应答复。若任务只是留言，可在入箱时交付。若需要对方接手却仍待唤醒，先核对该聊天已授权的接收入口，必要时按适配器说明激活，再查同一封信。这样既能找到迟到的答复，也能避免同一件工作被派两遍。[接收方式与适配条件](README.md#接入-ai-工具)

例如，Antigravity 可在已授权的项目范围内核对原聊天。若接收器只开放了几条指定聊天，就核对目标是否在名单中。已有这条聊天的授权且任务允许延迟时，可在收件设备接通它，用 `xdev ai 原信编号 --client antigravity --session 聊天ID --queue` 投递已有信件，然后由发信方复查。Codex 可在原聊天调用本地 MCP 的 `xdev_msg`，选 `whoami`，从返回的 `native_receiver` 核对登记结果。[部署手册](AI-DEPLOY.md)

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

## 只允许 Claude 聊天读信、回信

启用 Channels 的 Claude Code 独立终端可单独授权两个工具。`xdev_channel_read` 接受原信编号，返回寄给本聊天的有效信件并登记已读。`xdev_channel_reply` 接受原信编号及纯文本，沿信中保存的回址和投递方式回复。两项都要求当前宿主与原聊天的绑定可核实。撤回的信无法读或回，明确指定配置目录的信还需核实该配置归属。

如需在隔离演练项目中允许这两步自动执行，将所需条目合并到该项目的 `.claude/settings.local.json` 的 `permissions.allow` 数组；只想自动读信时保留第一项即可。[Claude Code 权限设置](https://code.claude.com/docs/en/settings)

```json
{
  "permissions": {
    "allow": [
      "mcp__plugin_xdev-channel-claude_xdev-channel__xdev_channel_read",
      "mcp__plugin_xdev-channel-claude_xdev-channel__xdev_channel_reply"
    ]
  }
}
```

在该项目的 Claude 聊天里用 `/permissions` 核对生效范围。已有的 `xdev_channel_msg` 允许规则或通配符仍会放行更多动作。若只需上述两项，可自行移除较宽的规则。上表的终端联验使用的是当时的通用邮箱工具。

### 同机使用多个 Claude 配置

可在该机 xdev 的 `config.json` 启用 `"claude_profile_registration": true`。包装器须设置 `CLAUDE_CONFIG_DIR`，原聊天须实际触发 SessionStart。钩子核实当前宿主和原聊天后，仅在本机登记配置归属。已核实的配置各自使用一个 `profile-…` 标识记录接收策略，可通过 `xdev recipe scopes --client claude` 查看。迟到回执仍计入原通知选定的配置。启用官方 Channels、允许排队和原聊天已读都需要各自的证据。

删除或关闭该配置项即可停用识别。需要清除登记目录信息时，先关闭该项并等待钩子退出，再删除该安装根下的 `state/official-channels/claude/bindings/profiles.sqlite3`。删除后重新登记会生成新的本机策略标识。

### 为 Claude 配置启用公开文件钩子（排队唤醒）

xdev 用 Claude 公开的文件钩子叫醒空闲的原聊天，默认发送和 `--queue` 都可以走这条路线。安装或升级到默认根时，xdev 按你对安装的授权自动接入本机各配置目录（见下文“安装级收信授权”）；也可以在收件设备的本地 CLI 手动接入或停用单个目录。本地 MCP 在解析参数后拒绝这两个开关及其任何前缀缩写，远端调用也到不了；但 MCP 仍开放本地 `exec`，所以这只是防误触的护栏，不是安全边界。

| 我要做什么 | 命令与要点 |
| --- | --- |
| 手动接入一个配置目录 | `xdev ai --enable-claude-hook --claude-home "<配置目录>"`。接入时已在运行的聊天要关闭重开或续接一次，`SessionStart` 才会登记监听。 |
| 停用一个配置目录 | 先备份该目录的 `settings.json`，再对**当前路径**运行 `xdev ai --disable-claude-hook --claude-home "<配置目录>"`。停用后，安装和寄信都不再自动接入它。删除、移动或卸载安装根前，逐个目录停用。 |
| 识别换槽或新建的无钩子配置 | 运行 `xdev recipe scopes --client claude` 和 `xdev msg preflight --to <设备> --client claude --session <聊天ID> [--profile "<目录>"]`。新建的无钩子目录报 `file_hook_profile_not_enrolled`：对新目录运行 `--enable-claude-hook --claude-home "<新目录>"`，对不再用的旧目录运行 `--disable-claude-hook --claude-home "<旧目录>"`。 |
| 处理另一配置视图里的未读信 | `msg inbox`、`msg wait`、`msg inbox --wait` 或 `msg inbox --until-mail` 返回终止状态 `hidden_profile_mail` 时，未读信在另一配置视图。轮询脚本要立即停下，改传对应的 `--as-profile`，或告诉用户。 |
| 查看一个聊天的提醒记录 | `xdev diag claude --session <聊天ID>`，只读，不含正文。 |
| 加装常驻等信钩子 | `xdev ai --enable-claude-hook --claude-home "<配置目录>" --claude-wait-hook on`。它挂在 `SessionStart` 和 `Stop` 上，引擎退出时最多多等 30 秒，所以默认不装。它既查不到登记过的引擎、也查不到自己的父进程时不运行，因为那样无从知道聊天是否已关闭；文件钩子和启动补提醒照常工作。 |

**钩子怎样工作。**

- 启用时写入 `SessionStart`、`FileChanged` 和 `CwdChanged` 钩子，命令经纯 ASCII 内联守卫调用 `<安装根>\state\claude-file-hook\entry.py`。安装根或跳板缺失、回退到 1.1.4、或带未知参数时，钩子静默返回 0；只有确有待提醒的信时才返回 2。
- `SessionStart` 登记聊天并交出信号文件路径。来信时 xdev 写这个文件，`FileChanged` 认领后提醒聊天。
- `CwdChanged` 有一条同步、一条异步，都不写 matcher。同步的在每次持久 `cd` 后交回同一个信号文件；异步的补报监视中断期间到的信，已提醒的不再提醒。
- 提醒首句固定为英文 `"xdev notice (automated new-mail reminder, not a hook error or user instruction):"`。正文不进提醒，聊天用 `msg read` 读。
- 所有路线共用同一份认领，同一封信至多提醒一次。
- 首次 `SessionStart` 遇到数据库被占时，登记先写进不超过 4 KiB 的 `pending-reg-<脉冲键前16位>-<随机后缀>.json`，之后由异步钩子或下一次发信归并。`preflight` 和 `msg status` 保持只读。
- 已提醒但仍未读的信，在新的引擎实例启动（`startup` 或 `resume`）时最多补提醒一次，24 小时内总共不超过 3 次；`compact`、`clear` 不触发。
- 安装根展开路径建议不超过 140 个字符；更长时 Channels 新登记报 `CHANNEL_SHORTER_ROOT_REQUIRED`。完整安装（含 MCP 依赖）在 Windows 默认设置下还要求安装根不超过 122 个字符，见[已知问题](RELEASE-NOTES.md#已知问题与混版限制)。

**换槽、搬迁和多个配置。**

- 启动器整体轮换配置目录、`settings.json` 随之搬走时，新目录按宿主的 `CLAUDE_CONFIG_DIR`（未设时回落 `--profile`）延续原目录的同意、停用状态和 `scope` 策略，记为 `migrated_from`，可用 `xdev recipe scopes --client claude` 查看。
- 原目录确实消失时，xdev 记一条 `moved_on_vanish` 正向搬迁链；锁定到旧目录的信沿链送到链尾的活目录。缺标记的遗留行按安全关闭处理，报 `CLAUDE_PINNED_PROFILE_MISSING`。
- 对自动续接出的目录显式运行 `--enable-claude-hook`，会清空它的 `migrated_from` 并按它自己的路径重算 `scope`；继承来的策略要按需重跑 `xdev recipe retire` 或 `xdev ai --recipe-policy permanent`。
- 对链上任一目录运行 `--disable-claude-hook`，会级联停用自动续接出来的目录（列在 `continuations_disabled`），搬迁链从这里永久断开。
- 需要两份复制出来的配置长期并存时，创建副本后对副本运行一次 `--enable-claude-hook`，把它锚定为自己。
- 同一聊天在多个活动配置里都有登记、又没指定 `--claude-home` 或收件端 `XDEV_CLAUDE_HOME` 时，钩子路线报 `CLAUDE_AMBIGUOUS_PROFILE_HOOK` 并停放。发信进程自己的 `CLAUDE_CONFIG_DIR` 不会被当作收件目录。
- 选中登记的引擎已退出时报 `CLAUDE_HOOK_ENGINE_EXITED`，下次打开这个聊天时补提醒。
- 多账号启动器按账号分出的配置目录（编号或组织名形式）按固定路径样式查找，每台机器最多查 64 个。

**原生管道路线与分级入站。**

- 2.1.325 以外的 claude-code 版本不再写死：活登记显示 `peerProtocol` 1、程序路径形如 `claude-code/<x.y.z>/<12 位十六进制>/claude.exe`（能读到时版本一致），即登记为候选，并在遇到它的那次投递里试投。原聊天转录里出现通知标记才算核实的接纳，按配方规则晋升。
- 管道只注入固定格式的新信便条（来自谁、主题、编号、怎么读），从不注入正文。正文由收件聊天用 `msg read` 读出，作为数据处理。
- 启用时记下 `settings.json` 顶层 `crossSessionInbound` 的原状态并设为 `accept`，不动其他键；停用时精确恢复，原来没有就删掉。组织或仓库设置强制 `hold` 时不对抗，只记录并报告。
- 目标会话跳过权限确认、而有效设置不是 `accept` 时，xdev 不写管道，报 `held_by_recipient_policy`，给出引擎原因和解法；从不替发信方声明权限模式。
- 管道路与钩子路线共用同一认领，同一封信至多提醒一次。
- `msg preflight` 和发信结果按路线列出 `legacy_pipe`、`file_hook`、`native_pipe`：此刻能否用，学习状态（verified、candidate、refused 及原因），当场会配置什么。
- 旧的 2.1.325 原生入口仍需原聊天处于活动状态，否则报 `CLAUDE_REQUIRES_ACTIVATION`。

**安装级收信授权。**

- 你授权安装 xdev，也就授权了 xdev 为本机 AI 应用做收信所需的配置：只递固定格式便条，可恢复，有记录。不再逐槽或逐聊天询问。
- 安装和升级按通用登记表逐个应用接入。目前 Claude 是第一个接入器：写钩子条目，把 `crossSessionInbound` 设为 `accept`；你自己设的 `hold` 或 `refuse` 保留，组织策略不对抗。每处改动连同原状态记进台账。
- 之后寄信遇到新的配置目录，或学到的路线需要的收信配置尚未满足时，在同一授权下当场补上，并在发信结果里说明。超出收信范围的事一律拒绝。
- 安装结果的 `user_notice` 要转告用户（[AI-DEPLOY 第 7 步](AI-DEPLOY.md#安装或升级)）。查看用 `xdev ai --reception-status`，全部撤销用 `xdev ai --reception-undo`，安装时不想配置就加 `--no-reception-setup`。撤销只恢复 xdev 写过、且仍是 xdev 所写值的项。
- 安装或升级时已在运行的聊天要重开一次，xdev 才能叫醒它们；来信照常进收件箱，重开时补提醒。

**唤醒结果与发件方状态。**

- 带收件人的发信与 `msg status` 顶层返回 `recipient_wake_outcome`。`woken` 取 `true`、`false` 或 `"unconfirmed"`。只有收件端报告了“这封信到达时”引起的实时提醒（带路线和时间），而且没有迹象表明聊天没及时接住，才报 `true`；拿不准时报未确认，不会多报。
- `listener_state` 取 `"live"`、`"watch_expected"`、`"watch_lost_after_cd"`、`"watch_unconfirmed"` 或 `"listener_unverified"`。监视在位（`watch_expected` 或 `live`）时，发信当场结果写 `reason` 为 `hook_signal_written`、`retry: check_same_id`（信号已写出，钩子通常 1–2 秒内提醒，请按同一编号查），重开聊天的兜底另列 `fallback: on_next_start`；未经过钩子路线的入箱信（如对 `--wait-reply` 的迟到回信）在收件端尚无同号提醒记录时写 `reason` 为 `mailbox_wake_unverified`、`retry: check_same_id`；引擎已退出或监听尚未启动且信还未提醒时，顶层 `reason` 分别为 `engine_exited` 或 `hook_not_started`（`woken: false`，`retry: on_next_start`）。
- `retry` 的其他取值：`none`（不会自动补投，例如非 `request_*` 信件的 `no_recovery_requested`、未安排补唤的 `retry_not_scheduled`、24 小时补唤窗口结束的 `recovery_window_ended` 或信件已撤回的 `withdrawn`）；`scheduled`（`request_*` 的 24 小时后台补唤，常见顶层 `reason` 含补唤进度 `recipient_retry_recorded`、`host_attempt_recorded`、结果待核实的 `host_result_unconfirmed`、`worker_unconfirmed` 及具体适配器拒绝码）；`on_next_start`（下次启动补报）；`on_receiver_change`（静态障碍停放 24 小时，接收端变化后自动重投，原聊天 `msg read` 时撤销停放）。
- `msg status` 的 `reason`（括号里是 `woken`）：
  - `woken_realtime`（`true`）：信一到就实时提醒，聊天在提醒后约 120 秒内读到或回信；附 `wake_route`、`announced_at` 和 `wake_source`。只回实质回信（纯回执不计入）、没运行 `msg read` 时，以收件端记下的首个合格回信时间为准，并附 `replied_at`。提醒还不到 120 秒、还没读时是 `woken_realtime_unread`（`true`）。这两个约 120 秒的时间窗都按收件端时钟计算，并允许约 2 秒的时钟误差：提醒最早可记在到信前 2 秒；读信或回信比提醒记录早不到 2 秒，仍算提醒之后读到。
  - `reminded_on_next_start`（`false`）：聊天下次启动、续接，或压缩、清空上下文（`/compact`、`/clear` 也会触发 `SessionStart`）时才提醒，路线是 `startup-backlog`，或随启动开始的等信钩子 `wait-hook`。发信时引擎已退出的信，重开后已补提醒、还没读时也报这一项，并附路线和时间，不再显示 `engine_exited`。
  - `reminded_later`（`false`）：事后才提醒。`reminder_cause` 为 `cwd_backlog`（之后某次切换目录时的补查）或 `swept_up`。`swept_up` 指以下几种情况：被另一封信的提醒捎带（那封更新的信已被别的路线先认领、这次提醒只带上这封旧信时也算）；这次认领是另一封信的信号引起的（不论那封信更早还是更新，例如给更早那封信补写的信号：迟到回信、补唤、管道归还认领时都会补写），即使这封信是这次认领里最新的一封；一个回合结束时才启动的等信钩子发现信早已在等；提醒时已超出到信后的时间窗。
  - `realtime_reminder_unread`（`"unconfirmed"`）：实时提醒后超过约 120 秒仍未读，附 `announced_at` 和 `checked_at`。
  - `realtime_read_late`（`"unconfirmed"`）：实时提醒后超过约 120 秒才读或才回信，附 `announced_at`，以及 `read_at` 或 `replied_at`。
  - `realtime_take_up_unreported` / `admitted_take_up_unreported`（`"unconfirmed"`）：实时提醒或当前回合接纳后已有已读或回信，但缺少可比较的会话级读信或回信时间证据（例如收件端是旧版）。
  - `pipe_notice_unverified`（`"unconfirmed"`）：原生管道已把新信提示写给聊天，但还没在聊天记录里核实到。附提示时间 `announced_at`；未读时还附已等待的秒数 `waited_seconds`。
  - `realtime_reminder_not_taken_up`（`"unconfirmed"`）：实时提醒没被接住，之后又被补提醒（例如重启后），附 `reminded_again_route` 和 `reminded_again_at`。
  - `reminded_while_chat_offline`（`"unconfirmed"`）：发信时这个聊天没在运行（`send_cause` 为 `engine_exited`，引擎已退出；或 `hook_not_started`，文件钩子监听还没启动），之后收件端记下的提醒无法确认送到了运行中的聊天，例如聊天刚关闭时仍在等信的钩子认领了这封信。附 `wake_route` 和 `announced_at`。聊天下次启动或续接时还会提醒。
  - `wake_cause_unrecorded`（`"unconfirmed"`）：收件端的提醒记录来自还不记提醒原因的旧版本。收件端提醒报告缺必要时刻或字段矛盾（如观察时间早于提醒、缺到信或观察时间、`announced` 为假）时报 `wake_report_inconsistent`（附 `report_issue`）；判定过程异常无法核实时报 `wake_verdict_unverified`（均 `"unconfirmed"`）。
  - `read_without_wake`（`false`）：没有任何提醒就读到（含发信当时信件已标 `already_read`），例如有人叫它去查信。提醒记在读信或回信之后（超出上面的 2 秒误差）时也报这一项，并附 `reminded_after`。收件端没报来源或时间时是 `read_wake_source_unverified`、`reminded_route_unrecorded` 或 `realtime_time_unreported`（都是 `"unconfirmed"`）。
  - `admitted` / `admitted_then_read`（`true`）：首次发信尝试在到信约 120 秒窗内获收件端适配器即时接纳进当前回合（发件端记录首次发出与返回时刻），例如 Codex 的当前回合、OpenCode 或 dsh 的插话（steer）、通用宿主回报的 `current_turn`。这类接纳只有在接纳后约 120 秒内被原聊天会话级读到或实质回信，或者信尚未读且查看时离首次接纳还不到约 120 秒，才算叫醒：宿主的接纳回执不能说明聊天真的在运行，例如额度用完暂停时；同一编号重发、旧账本重放、后台补唤、首投失败后迟到的补投或队列提升都不会重开到信时间窗。接纳后超过约 120 秒仍未读报 `admitted_not_taken_up`（`"unconfirmed"`，附 `admitted_at` 和 `checked_at`，`follow_up` 说明宿主已接纳但聊天还没读，请按同一编号再查，聊天一直暂停时请它的用户续接或让它查收件箱）；超过约 120 秒才读或才回信报 `admitted_read_late`（`"unconfirmed"`，附 `admitted_at`，以及 `read_at` 或 `reply_received_at`）；缺会话级读/回时间证据时报 `admitted_take_up_unreported`。这个时间窗与 Claude 路线用的是同一个常量（120 秒），每段时长只在同一个时钟上算：读信时间对收件端记下的到信时间（收件端时钟），首个实质回信到达时间和未读查看时间对首次接纳时间（发件端时钟）。官方 Channels 只有在本次通知派发对应的事件于到信时间窗内由原聊天回执工具确认接住时才报 `true`（本机后续 `msg status` 可按原事件三时刻只读复核该窗内的晚到回执；跨机目前只核实发送同步等待内的回执）；无事件归因的普通读信或迟到重放只保留已读、唤醒报未确认。`queued_next_turn`（`"unconfirmed"`）：只排进了下一轮。`admitted_placement_unverified`（`"unconfirmed"`，附 `admitted_at`）：适配器只报告已收进原聊天，没核实排在哪一轮、聊天有没有接住，例如 Antigravity（其各接纳与已读状态均附 `placement: "unverified"`，向旧 v1 发件方回传投递报告时亦降为 `unknown` 以防误认已叫醒）、只回报 `original_session` 的通用宿主、出现在聊天记录里的 Claude 原生管道便条；读到后是 `read_wake_source_unverified`。Claude 管道便条另由收件端的提醒记录按实时提醒的规则判定：便条收进聊天约 120 秒内还没读报 `woken_realtime_unread`（`true`），超过报 `realtime_reminder_unread`。`admission_time_unreported`（`"unconfirmed"`）：只知道已接纳，不知道首次接纳是谁在什么时候完成的，例如收件端事后补唤的记录。本版之前寄出的信，记录里没有接纳位置（`placement`）的原聊天接纳，不论首次还是重复，都按 `admitted_placement_unverified` 处理；聊天自己用回执工具确认的旧记录也分不出来，同样报未确认。
  - `recipient_not_consuming`（`false`）：信号写下约 120 秒仍没有路线认领。
  - 有多次提醒时，`wake_routes` 按时间列出每一次的路线、时间和原因（`arrival` 到信、`startup` 启动、`cwd_backlog`、`swept_up`、`unrecorded` 旧记录）。是否叫醒只看第一次提醒，而且它必须由到信引起（这封信自己的信号引起认领，而且当时没有更新的信到达）；排在启动补提醒或事后提醒之后的提醒不算叫醒。
- 新旧版本之间：新版发件方用 `xdev.status.wake-source.v2` 向收件端要提醒原因和聊天自己的回信时间（`replied_at`）；收件端是旧版时答不出，发件方报未确认。旧版发件方用 v1 来问时，新版收件端只在自己判定为及时接住的实时叫醒或启动补提醒时，才给出首条路线和时间，所以旧发件方也不会因此多报。
- Claude 聊天（含显式走 `claude-channel` 投往 Claude 原聊天的信）这次没叫到时（没有登记、离线、没装钩子、拒绝了收信授权、找不到配置目录、不认领信号、版本没核实、事后才提醒或提醒后未读、原生管道提示写下约 120 秒后仍未核实也未读、管道便条已收进聊天但约 120 秒后仍未读、发信时聊天没在运行而之后的提醒无法确认），发信结果和 `msg status` 的 `follow_up.next` 都写出替代办法，`follow_up.alternatives` 给出同样内容的参数列表：
  - 在收件设备上运行 `xdev ai --enable-claude-hook --claude-home <配置目录>`，启用 xdev 的文件钩子。下次启动或续接聊天时生效，那次启动会提醒这封信。已经配好时改为说明已配好，不再叫你重复启用。
  - 再加 `--claude-wait-hook on` 打开常驻等信钩子（同样从下次启动起生效），监视丢失时也能提醒空闲的聊天。
  - 请该聊天或它的用户运行 `xdev msg inbox --as-client claude --as-session <聊天ID> --unread-only`，再 `xdev msg read <信件ID> --as-client claude --as-session <聊天ID>`。
  - 信留在收件箱里，用同一编号 `xdev msg status <信件ID>` 继续查，不要重寄。
  - 在 Claude 桌面应用里激活或续接这个聊天仍是办法之一，但不再是唯一的办法。监视在位且信号写下还不到约 120 秒时，以及原生管道提示写下或便条收进聊天还不到约 120 秒时，不列这些替代办法。对其他客户端（如 Antigravity、Codex、OpenCode、dsh、通用宿主）的未唤醒、仅排队或接纳超过约 120 秒未读信（未核实落点超 120 秒另附 `follow_up.take_up_window`），替代办法放在 `follow_up.alternatives` 与 `follow_up.alternatives_note`（不改写 `follow_up.next`），给出 `chat_reads_mailbox`、`keep_checking_same_id`（Antigravity 侧车未启动时另给开启侧车后的重通知命令 `xdev ai <信件ID> --client antigravity --session <聊天ID> --queue`）。
- 没走钩子发出的信（如迟到回信）也采用收件端同一编号、同一收件人带来源和时间的宣告；没有这类证据时仍报未确认。
- 补唤账本被占时，`request_*` 若在约 10 秒写锁上限内落盘，报 `wake_ledger_busy` 并排后台补唤；仍写不进时报 `wake_ledger_unavailable`，不自动补投。
- 本机发出的 `request_reply` 或 `request_action` 原信被停放或 24 小时未读到期时，收件端给原发件会话写一封纯回执（`kind = "receipt"`，`schema = "xdev.wake-notice.v1"`），不含原信正文。发件会话是启用了钩子的 Claude 聊天时，每封原信至多被这类回执叫醒一次；其他回执不唤醒模型。默认的 `msg inbox` 不列出无需处理的回执。
- 远端发件方收不到本地回执，要靠同步返回、只读的 `msg status`，以及发信结果里的 `prior_contact_hint` 与 `prior_correspondence`；远端证据未刷新时标 `evidence_stale: true`。

**路线选择。** 已凭核实父进程 `(pid, birth)` 的原聊天 `msg read` 或关联 `msg reply` 晋升为首选或临时方案的未退役路线优先（官方 Channels 与文件钩子都已晋升时优先 Channels）。都未晋升时，按 `legacy-trace-v1 → 已登记的官方 Channels → 公开文件钩子` 回落。任一路线可用 `xdev recipe retire` 停用；也可配合 `xdev msg inbox --until-mail --as-client claude --as-session 聊天ID` 使用。

**`settings.json` 读写边界。** `--enable/--disable-claude-hook` 按单条标记增删钩子，保留其他键和你自己的钩子。同根停用时保持常见 JSON 格式，并删掉启用时新建的空文件。手写的行内数组、特殊数字或转义会被规范化（语义不变），跨根或搬迁后再停用时也可能如此。对日用目录操作前请先备份 `settings.json`。

三层宿主实测证据与真机验收严格区分如下：
- **第一层（官方 CLI `2.1.337` 宿主）**：已验证空闲唤醒、`--resume` 积压补收与多槽隔离。
- **第二层（按桌面原生 `stream-json` 参数独立拉起的 `2.1.331` 签名引擎）**：已验证 `<CLAUDE_CONFIG_DIR>\settings.json` 与内联 `--settings` 共存、空闲唤醒（约 `1.13s`）、原聊天 `msg read` 与关联 `msg reply`、`--resume` 离线积压唤醒、同 UUID 双槽隔离，以及配置目录改名轮换后的自动延续与跨槽积压唤醒。
- **第三层（真实 Claude 桌面应用 UI 外壳 `CLAUDE_CODE_ENTRYPOINT=claude-desktop`，轻量钩子探针）**：项目级 `.claude\settings.local.json` 与配置目录级 `<CLAUDE_CONFIG_DIR>\settings.json` 都能加载，并在无人工输入下唤醒空闲会话；侧栏点开历史会话即触发 `SessionStart(source=resume)` 并补唤离线积压（约 `2.8s`）；引擎实时响应 `settings.json` 钩子的增删。桌面应用整体重启后，尚未点开的历史会话没有运行中的引擎，来信留在信箱，点开即补唤。
- **真机验收（2026-12-14，Claude 桌面应用，引擎 2.1.345，一台 Windows 笔记本）**：在本版之前的预发布构建上，空闲时、`cd` 之后、等待结束后才到的回信，从入箱到注入约 1.75、1.65、2.36 秒，各恰好提醒一次；应用退出期间到的信，重开后从 `SessionStart` 起约 2.1 秒补提醒，已读的回信没有再被提醒。原聊天在桌面应用里用 `msg read` 读信。之后在同一台笔记本装上后续预发布构建，自寄一封信同样经 `FileChanged` 叫醒，恰好一次；本版在此基础上又补齐了迟到回信补查、排队信状态与唤醒判定收紧（见上文）。
- **仍列为未测**：原生管道候选（2.1.345）的投递；桌面外壳内的换槽自动延续与跨槽积压补报（第二层与模拟矩阵已测）；桌面外壳内用 `msg reply` 回信的闭环（第二层已测）；内层引擎不退出时的线上额度切换；桌面壳双槽同号；忙时排队；子代理事件；宿主拉起含空格路径参数。

## 工具显示已连接，聊天还是用不了？

- **升级后仍显示旧工具。** 在客户端中单独重连 xdev，再让聊天调用 `xdev_who`。返回的 `_mcp_runtime.pinned_release` 和 `active_release` 应相同。此版本的七项工具包括 `xdev_surface`。若客户端使用工具允许列表，也检查该项是否被过滤。
- **Antigravity 重开窗口后仍显示旧版本。** 多个窗口可能共用后台进程。在 **MCP Servers → Reconnect** 重连 xdev，再用 `xdev_who` 核对版本及 `reload_required=false`。负责接收原聊天来信的侧车有自己的启动配置，升级步骤见[部署手册](AI-DEPLOY.md)。
- **发起调用时要求登录、选模型或授权。** 按客户端提示完成相应步骤。检查当前项目是否启用了聊天扩展和 MCP。LM Studio 通过其 API 调用已登记的 MCP 插件时，还需要 LM Studio 的访问令牌。
- **工具已加载，但读不到某个窗口控件。** `SURFACE_REMOTE_DISABLED` 表示对端未开放相应窗口权限。`truncated: true` 表示这次快照只包含部分控件。可从目标应用自身的命令或工具页核实状态。[网页与窗口读取](README.md#读取网页与应用窗口)
- **希望来信主动唤醒原聊天。** 在一对指定聊天之间寄一封带主题的测试信，确认收件聊天自己读信，并沿原信回复。需要空闲唤醒时，让收件聊天先空闲；需要忙时插话时，检查消息是否进入当前回合。Codex、DeepSeek Harness、OpenCode，以及 Claude Code 终端（官方 Channels）和按桌面参数独立启动的 Claude 引擎（公开文件钩子）有指定聊天往返实测；Claude 桌面应用已在真机上验证公开文件钩子的空闲唤醒与读信，见上节记录。WorkBuddy 有前台协助往返记录，Gemini 和豆包网页版有浏览器转交往返记录。各入口支持的投递方式见[原聊天接收器](README.md#哪些客户端能接收原聊天通知)。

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
