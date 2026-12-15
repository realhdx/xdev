# xdev Windows Pair 1.1.6

**简体中文** · [English](RELEASE-NOTES.en.md)

本说明写给正在用 1.1.4 的用户。1.1.5 只在本地装过，没有公开发布；它的改动全部包含在 1.1.6 里。从 1.1.4 可以直接升级到 1.1.6。[下载 1.1.6](https://github.com/realhdx/xdev/releases/tag/v1.1.6) · [安装手册](README.md) · [AI 部署指南](AI-DEPLOY.md)

## 从 1.1.4 升级后有什么变化？

- **空闲的 Claude 聊天能被来信叫醒。** xdev 用 Claude 公开的文件钩子（`SessionStart`、`FileChanged`、`CwdChanged`）提醒原聊天，配方名 `documented-file-hook-v1`。[客户端说明](CLIENTS.md#为-claude-配置启用公开文件钩子排队唤醒)
- **安装时一并配置收信。** 安装或升级到默认根时，xdev 按你对安装的授权，为本机各 Claude 配置目录接好收信钩子。只递固定格式的新信便条，可撤销，有台账。
- **收信路线会自己学习。** xdev 按原聊天实际读信、回信的记录给每个配置选首选路线。不想再用的路线用 `xdev recipe retire` 停用；确认可靠的路线可用 `xdev ai --recipe-policy permanent` 固定。
- **默认发送就能叫醒 Claude。** 不必再加 `--queue`。对 Claude 用 `--idle-only` 或 `--steer` 时，xdev 改按排队寄出，并在结果的 `delivery_mapping` 里写明。
- **发信方看得到真实结果。** 发信结果和 `msg status` 都带 `recipient_wake_outcome`：叫醒没有、为什么、会不会自动再试。
- **等待结束后才到的回信也会提醒你。** 用 `--wait-reply` 等过回信的聊天，回信晚到时会被提醒一次。
- **只读诊断。** `xdev diag claude --session <聊天ID>` 列出某个本机聊天的钩子调用、信号写入和宣告记录，不含信件正文。
- **其他改进。** 补唤账本改用 `WAL`；常用查询不再拿写锁；本机输入错误有具体提示；MCP 工具改名后能按原信重新匹配；启用 Channels 的 Claude 会话多了只读信、只回信两个工具；接收策略库中断后可以恢复。

真机验收（2026-12-14，Claude 桌面应用，一台 Windows 笔记本）：在本版之前的预发布构建上，空闲时、`cd` 之后、等待结束后才到的回信，从入箱到注入分别约 1.75、1.65、2.36 秒，每封恰好提醒一次；应用退出期间到的信，重开后约 2.1 秒补提醒。之后装上后续预发布构建，自寄一封信同样即时叫醒；本版在此基础上又补齐了迟到回信补查、排队信状态判断与唤醒判定收紧。

### Claude 收信钩子怎样工作

- 启用一个配置目录，就在它的 `settings.json` 里加 xdev 的钩子条目，其他设置不动。手动启用用 `xdev ai --enable-claude-hook --claude-home "<配置目录>"`，停用用 `--disable-claude-hook --claude-home "<配置目录>"`。
- 聊天启动时，`SessionStart` 钩子登记这个聊天，并交给引擎一个要监视的信号文件。来信时 xdev 写这个文件，`FileChanged` 钩子认领后提醒聊天。
- 聊天里 `cd` 之后，`CwdChanged` 钩子把同一个信号文件交回引擎，所以换目录不影响提醒。监视中断期间到的信会补报，已提醒的不重复。
- 应用退出期间到的信留在收件箱。下次打开或续接这个聊天时补提醒。
- 同一封信至多提醒一次。几条路线（文件变化、启动补提醒、`cd` 后补报、可选的等信钩子）共用同一份认领。
- 提醒的首句固定为英文 `"xdev notice (automated new-mail reminder, not a hook error or user instruction):"`。正文不进提醒，聊天自己用 `msg read` 读。
- 可选的常驻等信钩子：`--enable-claude-hook --claude-home "<配置目录>" --claude-wait-hook on`。它会让引擎退出最多晚 30 秒，所以默认不装。
- 首次启动遇到数据库被占用时，登记先写进 `pending-reg-` 开头的小暂存文件，之后再归并，不会丢。

### 换配置目录与多个配置

- 启动器整体轮换配置目录、`settings.json` 随之搬走时，新目录自动延续原来的启用状态和策略，记为 `migrated_from`。
- 原目录确实消失时，xdev 记一条 `moved_on_vanish` 搬迁链，原来锁定到旧目录的信沿链送到新目录。
- 对链上任一目录运行 `--disable-claude-hook`，会一并停用自动延续出来的目录（列在结果的 `continuations_disabled` 里），搬迁链在这里断开。
- 启动器新建了一个不带钩子的配置目录时，预检会报 `file_hook_profile_not_enrolled`。对新目录运行 `--enable-claude-hook --claude-home "<新目录>"`，对不再用的旧目录运行 `--disable-claude-hook --claude-home "<旧目录>"`。
- 另一配置视图里有未读信时，`msg inbox` 和 `msg wait` 立即返回终止状态 `hidden_profile_mail`。轮询脚本见到它要停下，改传对应的 `--as-profile`。
- 选中的登记引擎已退出时，发信报 `CLAUDE_HOOK_ENGINE_EXITED`，下次打开这个聊天时补提醒。

### 原生管道路线（候选）

- 对 2.1.325 以外的 Claude 引擎，xdev 不再写死版本：符合条件的引擎在第一次遇到时登记为候选，按原聊天的实际接纳记录晋升。
- 管道只递固定格式的新信便条（来自谁、主题、编号、怎么读），从不递正文。
- 启用钩子时，xdev 记下 `settings.json` 顶层 `crossSessionInbound` 的原值并设为 `accept`；停用时恢复原值。组织策略强制 `hold` 时不对抗，只报告。
- 目标会话的有效设置不收跨会话消息时，xdev 不写管道，报 `held_by_recipient_policy` 并给出原因。
- `msg preflight` 和发信结果按路线列出 `legacy_pipe`、`file_hook`、`native_pipe`：此刻能否用，学习状态（verified、candidate、refused）。
- 旧的 2.1.325 原生入口仍需原聊天处于活动状态，否则报 `CLAUDE_REQUIRES_ACTIVATION`。

### 发信方能看到的状态

- `recipient_wake_outcome` 的 `woken` 取 `true`、`false` 或 `"unconfirmed"`。只有收件端报告了这封信到达时引起的实时提醒（带路线和时间），而且没有迹象表明聊天没及时接住，才报 `true`。
- `retry` 说明会不会再试：`none`、`scheduled`（24 小时后台补唤）、`on_next_start`（下次打开聊天时提醒）、`on_receiver_change`（等收件端条件变化）。监视在位时报 `check_same_id`，并另列 `fallback: on_next_start`。
- `listener_state` 取 `"live"`、`"watch_expected"`、`"watch_lost_after_cd"`、`"watch_unconfirmed"` 或 `"listener_unverified"`。
- 事后查 `msg status` 能区分：实时提醒（`woken_realtime`）、启动补提醒（`reminded_on_next_start`，也包括聊天压缩或清空上下文时的补提醒）、事后才提醒（`reminded_later`，例如之后某次切换目录时补查到，或被另一封信的提醒捎带，包括那封更新的信已被别的路线先认领的情况，以及这次认领是给另一封信补写的信号引起的情况，即使这封信是认领里最新的一封）、没提醒就读到（`read_without_wake`）。信号写下约 120 秒仍没人认领，报 `recipient_not_consuming`。
- 实时提醒之后超过约 120 秒才读（只回信不读时看回信时间）、一直没读，或者没接住又被补提醒时，报 `woken: "unconfirmed"`，原因分别是 `realtime_read_late`、`realtime_reminder_unread`、`realtime_reminder_not_taken_up`，并写出提醒时间和读到、回信（或查看）的时间。有多次提醒时，`wake_routes` 按时间列出每一次。完整的原因列表见[客户端说明](CLIENTS.md)。
- 只排进收件聊天下一轮的信（例如 Codex 的队列），之后被读到时，`msg status` 报 `woken: "unconfirmed"`，原因 `read_wake_source_unverified`，不再当作实时叫醒；还没读时原因是 `queued_next_turn`。收件端另有到信时的实时提醒记录时，仍报 `true`。
- 原生入口只报告“已收进原聊天”、没核实排在哪一轮、也没核实聊天有没有接住的信（例如 Antigravity、只回报 `original_session` 的通用宿主、出现在聊天记录里的 Claude 原生管道便条），还没读时报 `woken: "unconfirmed"`、原因 `admitted_placement_unverified`，读到后原因是 `read_wake_source_unverified`。Claude 管道便条有收件端的提醒记录时，按实时提醒的 120 秒规则判定：便条收进聊天约 120 秒内还没读报 `true`（`woken_realtime_unread`），超过报 `realtime_reminder_unread`，并列出替代办法。只知道已接纳、不知道首次接纳何时由谁完成的（例如收件端事后补唤的记录），原因是 `admission_time_unreported`。Codex 当前回合的即时接纳（以及 OpenCode、dsh 的插话和通用宿主回报的 `current_turn`）只在首次发信尝试于到信约 120 秒窗内获接纳、且接纳后约 120 秒内被原聊天会话级读到或实质回信时报 `true`（尚未读且查看时离首次接纳还不到约 120 秒时也报 `true`；同号重发、旧账重放、后台补唤、首投失败后的迟到补投或队列提升都不重开时间窗）；超过约 120 秒仍未读报 `woken: "unconfirmed"`、原因 `admitted_not_taken_up`，附接纳和查看时间，并说明宿主已接纳但聊天还没读（例如聊天额度用完暂停），请按同一编号再查；超过约 120 秒才读或才回信报 `admitted_read_late`，附接纳时间和读信或回信时间；缺会话级读/回时间时报 `admitted_take_up_unreported`。官方 Channels 只有在本次通知派发事件于到信时间窗内由原聊天回执工具确认接住时才报 `true`（本机 `msg status` 可按原事件时刻补核该窗内的回执，跨机仅核实发送等待内的回执），无事件归因的普通读信或迟到重放报未确认。本版之前寄出、记录里没有接纳位置的原聊天接纳（首次或重复，也包括回执工具的旧记录）一律报未确认。
- 发信时聊天没在运行（引擎已退出，或文件钩子监听还没启动）的信，之后记下的提醒无法确认送到了运行中的聊天，报 `woken: "unconfirmed"`、原因 `reminded_while_chat_offline`。聊天刚关闭、仍在等信的钩子不再认领新到的信，留给聊天下次启动时提醒；既查不到登记过的引擎、也查不到父进程的等信钩子不再运行。
- Claude 聊天（含 `claude-channel` 路线）这次没叫到时，发信结果和 `msg status` 不再只建议在桌面应用里激活聊天，而是写出可行的替代办法：在收件设备上启用文件钩子（或等信钩子）的命令，下次启动或续接时生效；请聊天或它的用户查收件箱的命令；信留在收件箱，按同一编号继续查。钩子已经配好时直接说明，不再叫你重复启用。未走钩子路线的入箱信（如对 `--wait-reply` 的迟到回信）在收件端尚无提醒记录时报 `mailbox_wake_unverified`（`retry: check_same_id`）；其他客户端未唤醒、仅排队或接纳超 120 秒未读时，`follow_up.alternatives` 也给出查收件箱与按原编号续查（Antigravity 侧车未启动时另给开启侧车后的重通知命令）。
- 本版发布前的预发布构建会把上面几种情况（启动时由等信钩子补提醒、切换目录时补查到、被另一封信捎带、提醒后很久才读、只报已收进原聊天、管道便条进了聊天记录却几小时没读、聊天关闭后仍在等信的钩子认领了信、旧信自己的提醒没认领成而后一封信被管道路线先认领时旧信被捎带提醒、本版之前寄出的原聊天重复接纳）报成 `woken: true`。这些修正只在隔离测试里验证过，没有做真机验收。
- 结果里的 `route_taken` 写实际走了哪条路线，`host_version` 写收件引擎的版本。
- 已知轮询解不开的障碍（例如钩子已停用、新目录未接入、多个活动配置分不清）会停放 24 小时，报 `on_receiver_change`；条件变了自动重投。
- 本机发出的 `request_reply` 或 `request_action` 原信被停放或 24 小时未读到期时，发件聊天会收到一封 `xdev.wake-notice.v1` 回执，不含原信正文。默认的 `msg inbox` 不列出无需处理的回执，加 `--include-notices` 可列出。
- 向同一收件人再发信时，若之前的信超过 120 秒还没有结果，发信结果会带 `prior_contact_hint` 提示。远端证据没刷新时标 `evidence_stale: true`。
- 补唤账本忙时，`request_reply` 报 `wake_ledger_busy` 并稍后补唤；账本持续不可用时报 `wake_ledger_unavailable`，不会自动补投。

### 等待结束后才到的回信

- 发信时加 `--wait-reply 60` 可以在本次调用里等回信。等待结束后才到的回信，会经发件聊天自己的路线提醒一次（Claude 走钩子，Codex 走队列）。
- 结果记在 `msg status <原信ID>` 的 `late_reply`：`delivered` 表示路线已确认；`not_submitted` 表示没交出去，并写明原因；`unknown` 表示结果不明，按同一编号核对，不要重寄；`failed` 表示没有确认提醒送到，`outcome` 写原因，例如：`error` 是提醒途中出了错（出错若在交出之后，提醒也可能已经送到），`chat_not_ready` 是当时找不到可以提醒的那个等回信的聊天（Codex 的回信被撤回也记成这一项），`already_read` 是回信在提醒前已经读过。`failed` 不会自动重试，回信没读的话可用 `msg wait --reply-to <原信ID>` 取回。
- 等待进程意外退出时，下一次本机 `msg` 命令会补这一次提醒。
- 等待结束时如果查收件箱碰上临时错误（例如数据库正被占用），`late_reply` 显示 `reply_check_pending`，原因 `reply_lookup_failed`，`next: recheck_on_next_msg`：回信也许已经到了，只是还没查成。之后的本机 `msg` 命令会再查（同一封两次查询至少隔 15 秒，连同第一次最多查 4 次），查到就提醒一次。本版发布前的预发布构建在这种情况下可能让回信一直未读、不再提醒。
- 4 次都查失败时显示 `reply_check_gave_up`，`next: check_inbox`：快速重查停止，之后的本机 `msg` 命令仍约每分钟补查一次。想马上拿到回信，用 `msg wait --reply-to <原信ID>`。无论走哪条路，同一封回信至多提醒一次。
- 回信到达时如果迟到回信账本正被占用、没能提醒，也由这个约每分钟一次的补查补上。补查只在之后有本机 `msg` 命令时进行。补查的记录在安装根的 `state\late-replies.scan`：文件的修改时间是上次补查的时间（没有要查的记录时不更新）；文件里至多两个数字，记的是查到了哪一行（这一行的时间和行号，查完最后一页时为空），不含信件编号、地址或正文。
- 本节和“已知问题”里说的“本机 `msg` 命令”都不包括 `msg whoami` 和 `msg wait`。另外，只有本机用过 `--wait-reply`、留下了迟到回信记录，这些命令才会做上面的补提醒和补查。

## 怎样升级

1. 从[发行页](https://github.com/realhdx/xdev/releases/tag/v1.1.6)下载 `xdev-windows-pair-1.1.6.zip` 和同名 `.sha256` 文件，核对校验值后解压。
2. 在解压目录运行 `py -3.14 -I -B -X utf8 verify.py .`。
3. 运行 `py -3.14 -I -B -X utf8 install.py status`，记下 `active` 摘要。
4. 运行 `py -3.14 -I -B -X utf8 install.py upgrade --expect-current <当前摘要>`。
5. 运行 `xdev --version`，应显示 `xdev 1.1.6 (windows-pair)`；`install.py status` 应显示 `active_verified: true`。
6. 两台配对设备逐台升级，都完成后各自运行 `xdev who --host <对机主名>` 核对。

依赖：Windows x64、64 位 CPython 3.14 和 Windows PowerShell。基础命令只用 Python 标准库。本地 MCP 用的 31 个第三方 Python 包已锁定版本，随包离线安装，不需联网。跨设备需要系统的 OpenSSH 与 SFTP。[运行条件](README.md#运行条件) · [第三方组件](AI-DEPLOY.md#第三方组件)

## 升级后要做的事

- **把每个已在运行的 Claude 聊天重开一次。** 升级时已经打开的聊天会加载新钩子，但没有在启动时向 xdev 登记，所以重开（关闭后重新打开，或续接）之前叫不醒它们。来信照常进收件箱，重开时补提醒。新打开的聊天不受影响。
- **转告安装结果里的 `user_notice`。** 它用白话说明改了哪些配置、为什么风险低、怎样撤销。
- **不想让 xdev 配置收信？** 升级时加 `--no-reception-setup`。随时可用 `xdev ai --reception-status` 查看台账，用 `xdev ai --reception-undo` 全部撤销。撤销只恢复 xdev 写过、且仍是 xdev 所写值的项；你后来自己改的值保留。
- **默认根以外的安装根**默认不配置收信，需要时加 `--reception-setup`；单机演练根（`--rehearsal`）不配置。
- **在各客户端重连 xdev 服务**，调用 `xdev_who`，确认 `reload_required` 为假。

### 接收策略库中断时

策略库遇到未识别的结构时暂停使用并报告 `unknown_schema`。下一次符合条件的投递会核验 SQLite 热回滚日志，恢复已提交的策略。需要离线维护时，先停止该安装目录的全部写入，再运行 `python recover_recipe_history.py --root "<安装根目录>" --quiesced`。只在有独立记录证明故障发生于首次建库时才加 `--confirmed-first-use`。

## 已知问题与混版限制

以下问题都列入 1.2.0 的处理范围。

- **学到的原生管道路线尚未实测。** 2.1.325 以外的引擎（例如 2.1.345）只登记为候选。眼下叫醒 Claude 靠公开文件钩子。（列入 1.2.0）
- **过期等待要等下一次本机 `msg` 命令才清理。** 等待进程意外退出后，补提醒在下一次本机 `msg` 命令时发生，没有定时器。（列入 1.2.0）
- **交给 Codex 的迟到回信没交出去时不再提醒。** `late_reply` 为 `not_submitted` 时，xdev 不另发提醒，也不自动重试；请按原信编号查 `msg status`。（列入 1.2.0）
- **多账号启动器的配置目录按固定路径样式查找。** 还没有做成可学习的配方；目录布局变了可能找不到，此时用 `--claude-home` 指定。（列入 1.2.0）
- **已在运行的聊天要重开一次。** 见上文“升级后要做的事”。（列入 1.2.0）
- **发信当场多半只能报未确认。** 钩子通常一两秒内提醒，但发信结果先返回，所以报 `woken: "unconfirmed"`、`reason: "hook_signal_written"` 和 `retry: check_same_id`。请按同一编号查 `msg status`。（列入 1.2.0）
- **引擎可能把提醒标成 “Stop hook blocking error”。** 这是 Claude 引擎对异步钩子输出的措辞。xdev 便条首句写明不是钩子错误。（列入 1.2.0）
- **只有本机启用钩子的 Claude 发件聊天会被回执叫醒。** 其他本机发件方只在收件箱里收到 `xdev.wake-notice.v1` 回执；跨设备发件方收不到这类回执，要靠发信时的结果和 `msg status`。（列入 1.2.0）
- **GitHub 信箱路线不报告实时提醒来源。** 经这条路线的信不会报 `woken: true`，请以已读和回信为准。（列入 1.2.0）
- **忙碌中的聊天读得慢时报未确认。** 实时提醒（包括 Claude 原生管道便条收进聊天）以后约 120 秒内没读到，`msg status` 就报 `woken: "unconfirmed"`（`realtime_reminder_unread` 或 `realtime_read_late`），即使聊天只是在忙一个长回合、之后确实因这次提醒读了信。这是有意少报，不会多报；请以已读和回信为准。（列入 1.2.0）
- **当前回合接纳后忙了很久才读，也报未确认。** Codex 当前回合、OpenCode 或 dsh 的插话、通用宿主的 `current_turn` 接纳，接纳后约 120 秒内没读到也没回信，就报 `admitted_not_taken_up` 或 `admitted_read_late`（`"unconfirmed"`），即使聊天只是在忙一个长回合。这是有意少报；请以已读和回信为准。旧版发件方按自己的记录判定，不受本版影响。（列入 1.2.0）
- **几封信前后脚到达时，较早的信可能报事后提醒。** 较早那封信自己的提醒没能及时认领，认领时已有更新的信到达，就分不清这次提醒是哪封信的到达引起的。这时较早的信报 `reminded_later`（`swept_up`，`false`），即使它其实是被自己的信号提醒的。这是有意少报。（列入 1.2.0）
- **升级前寄出的信，原聊天接纳一律报未确认。** 本版之前的发信记录不记接纳位置，分不出“聊天自己用回执工具确认”和“只收进了原聊天”。所以这类信报 `woken: "unconfirmed"`（`admitted_placement_unverified` 或 `read_wake_source_unverified`），不报 `true`。升级后寄出的信不受影响。（列入 1.2.0）
- **收件端是本版之前的构建时，Claude 信的叫醒结果多报未确认。** 提醒原因由收件端记录。收件端还是本版之前的构建，或提醒记录是升级前留下的，发件方报 `woken: "unconfirmed"`（例如 `wake_cause_unrecorded`），不会报 `true`。（列入 1.2.0）
- **`xdev diag claude` 不显示迟到回信的状态。** 请用 `msg status <原信ID>` 的 `late_reply`。（列入 1.2.0）
- **迟到回信的补查也要等之后的本机 `msg` 命令。** 查询失败后的重查、约每分钟一次的补查都在本机 `msg` 命令运行时进行，没有定时器；一直没有本机 `msg` 命令时，提醒会推迟到下一条命令。（列入 1.2.0）
- **极少数多重故障下，已经取回的回信还会被提醒一次。** 要先丢了一次提醒，聊天再用 `msg wait --reply-to` 取回回信，而取回时两次写迟到回信账本都失败；或者是升级前留下的、取回时写入失败的旧记录。之后的补查会再提醒一次。多出的是一次提醒，不会漏提醒。（列入 1.2.0）
- **提醒丢了以后、补查补上之前，`msg status` 看不出还欠一次提醒。** 回信到达时迟到回信账本正被占用、没能提醒，在之后的补查补上之前，`late_reply` 只显示普通的 `ended`。想马上拿到回信，用 `msg wait --reply-to <原信ID>`。（列入 1.2.0）
- **提醒之后的最后一次记账失败时，记录停在 `delivering`。** 提醒交出之后写迟到回信账本失败，或者进程在认领提醒之后被强行结束，`late_reply.state` 会一直是 `delivering`：`msg status` 不给结论，之后也不会再提醒；进程在交出提醒之前就被结束时，这次提醒根本没有发出。请用 `msg wait --reply-to <原信ID>` 查回信。（列入 1.2.0）
- **补唤账本被长时间独占时会降级。** 外部进程长时间占住账本时，`msg send` 在约 `10` 秒写锁上限内没有进度输出；超过后 `request_reply` 也报 `woken: false, retry: "none", reason: "wake_ledger_unavailable"`，不会自动补投。钩子已报引擎退出的信除外，仍报 `on_next_start`。（列入 1.2.0）
- **跨机 SSH 固定调用默认根。** 对机总是运行默认 `%LOCALAPPDATA%\CrossDeviceCollab\xdev.cmd`；单机演练根不能隔离对机的常规安装。（列入 1.2.0）
- **Antigravity 侧车返回非 200 状态时结果记为未知。** 报 `ANTIGRAVITY_ADMISSION_UNVERIFIED`，不自动补唤，请按原信编号核对。（列入 1.2.0）
- **完整安装时，安装根路径不要超过 122 个字符。** Windows 默认没有开启长路径支持（`LongPathsEnabled` 为 0）。首次安装 MCP 依赖时（新装，或原来用 `--cli-only` 装、这次升级才装依赖），xdev 先把 31 个第三方包展开到安装根下的临时目录 `.xdev-optional-<十六进制>\pip-site`，其中最深的文件比安装根多出 137 个字符；安装根一到 123 个字符，路径就达到 Windows 默认的 260 字符上限。这时 `install` 或 `upgrade` 失败，报错看不出真正的原因（实测 123 个字符时报 `[WinError 145]`，目录不是空的）；正在用的版本不变（新装则没有可用版本），临时目录里留下部分文件（根 123 个字符时约 650 个，根越长越多，实测 140 个字符时约 1350 个）。避免办法：换一个不超过 122 个字符的安装根（默认根约 45–60 个字符，不受影响）；或由管理员开启 Windows 长路径支持，再在新开的 PowerShell 里安装（这种做法本版没有实测）；只需要命令行、不需要 MCP 依赖时，加 `--cli-only`。依赖已经装好的安装，升级时复用原依赖，不受影响。留下的临时目录路径太长，资源管理器可能删不掉，可以运行 `cmd /c rd /s /q "\\?\<安装根>\.xdev-optional-<十六进制>"`。（列入 1.2.0）
- **Channels 新登记要求安装根路径不超过约 140 个字符。** 超过约 141 个字符时，Channels 新登记报 `CHANNEL_SHORTER_ROOT_REQUIRED`。这个限制与上一条无关，只装命令行（`--cli-only`）时也有。默认根约 45–60 个字符。（列入 1.2.0）
- **`xdev mcp` 启动约需 `3–4` 秒。** 主要花在导入第三方 MCP SDK；导入完成后首条响应 `< 0.2` 秒。（列入 1.2.0）
- **没有配置文件时，`deploy/clients.py inspect` 打出 Python 错误回溯。** 例如本机没有 VS Code 配置时，`py -3.14 -B deploy/clients.py inspect --product vscode` 最后一行是 `ValueError: Expected an existing physical client configuration file`，而不是 JSON 错误。这表示该客户端还没有可供脚本更新的配置文件，请改为在客户端里登记[手册中的启动命令](README.md#接入-ai-工具)。DeepSeek Harness 是例外：还没初始化时，`inspect --product dsh` 的最后一行是 `ValueError: Open DeepSeek Harness once to initialize its local profile`，先打开一次 DeepSeek Harness 再运行即可。（列入 1.2.0）
- **“已读”只表示读信命令已返回。** 不表示读者看完了全文；长信可能被宿主的输出上限截断。（列入 1.2.0）
- **混版并发登记时 Channels 偶发 `PermissionError`。** 1.1.6 与 1.1.4 的 Channels `SessionStart` 钩子在同一引擎上并发替换绑定文件时，可能以退出码 1 结束。结果安全：不会选错聊天，也不会误唤醒。（列入 1.2.0）
- **对端还是 1.1.4 时，部分新状态没有。** 停放、回执和 `recipient_wake_outcome` 由运行新版的一端生成；1.1.4 发件端会忽略不认识的字段。请求超时后始终按原信编号核对。（列入 1.2.0）

**验证范围。** 本版唤醒判定与适配器修复经 Claude、Codex 与 Antigravity 三席异构模型独立查全、交叉复核与隔离测试验证；2026-12-14 的桌面外壳真机唤醒验收在一台 Windows 笔记本上执行。UNC 或网络共享安装根、提权 SSH 会话和非 Windows 平台不在本版支持范围内。

## 从 1.1.6 回退到 1.1.4

1. **核对版本。** 在解压目录运行 `py -3.14 -I -B -X utf8 install.py status`，记下 `active` 摘要，并确认 `previous_product.version` 是你要回到的版本。
2. **停止活动入口。** 保存正在进行的聊天工作，停止后台收件或侧车服务。
3. **执行回退。** 运行 `py -3.14 -I -B -X utf8 install.py rollback --version 1.1.4 --expect-current <当前摘要>`。配对设备逐台回退，再用 `xdev --version` 和 `xdev who --host <对机主名>` 核对。[升级、回退与换机](README.md#升级回退与换机)
4. **收信配置怎么处理。** 回退时 1.1.6 先按台账把它为各配置目录改过的地方恢复原状，结果写在回退输出的 `reception` 里。你在 1.1.6 下手动 `--enable-claude-hook` 过的目录不在台账恢复范围内：回退前请先用 1.1.6 对它运行 `--disable-claude-hook --claude-home "<配置目录>"`，否则 `CwdChanged` 等条目和 `crossSessionInbound` 会留下。留下的钩子在 1.1.4 下静默返回 0，不报错。
5. **重启与重连。** 重启使用 Channels 的 Claude 宿主，在各客户端重连 xdev，用 `xdev_who` 确认已切回 1.1.4。
6. **数据兼容。** 补唤账本回退后保持 `WAL` 模式，1.1.4 可以正常读写。停放行和回执对 1.1.4 无影响。[历次版本记录](CHANGELOG.md)
