# 为已有聊天接入 xdev · Connecting an existing chat

[中文](#中文) · [English](#english)

## 中文

**用版本变化触发复查。** 宿主公开的版本、支持的入口、投递模式和接纳回执是适配数据。新版本出现时，在原有授权范围内检查它实际声明的能力；同版本的终端和桌面宿主也可能提供不同入口。用原信编号分别核实宿主接纳、原聊天已读和关联回信，再决定是否将试用方案保存在这一配置下。公开 API 需要身份验证时，使用服务商授予 xdev 的授权。

**先选入口。** 宿主已有公开的聊天查找和投递工具时，可以在本机配置[宿主发现](host-discovery.md)。能为宿主提供一个受信任的本地可执行程序时，可以使用便携接收器。需要随 xdev 维护的宿主专有逻辑，例如版本校验、还原原聊天或特殊的接纳证明，适合放入内置适配器。[现有接收器测试](../tests/test_portable_receivers.py)

**声明宿主能做的事。** 在适配器注册表声明聊天 ID 格式、支持的投递方式和接纳依据。宿主模块负责识别目标和提交短通知。正文、信件编号、回址和关联回复由公共消息层管理。区分这封信的去程和收件人沿原信回复时使用的回址。支持即时投递的宿主收到显式排队请求时，保留用户选择的延后语义。[适配器注册表](../src/adapters/sessions.py) · [投递契约](../src/adapters/delivery_contract.py)

**核实聊天身份。** 新适配器可以用环境变量提示本机地址。登记收件器或展示一个聊天的未读信息时，须核实当前调用属于该聊天。子进程可能继承父聊天的环境变量。

**Channels 权限设计（拟议）。** 现有 `xdev_channel_msg` 的 16 种动作共用一个宿主工具权限。计划将读信和回复另设为可分别授权的工具：读信只接受原信编号，返回正文并登记已读；回复只接受原信编号和正文，沿已存回址发送。两者都须核对通知确实投给当前绑定聊天。验收应覆盖只准读信时回复仍需批准，以及其他聊天的信件保持未读。

**让状态有据可查。** 工具已加载、指定聊天已登记、宿主允许推送、通知已排队或已接纳、原聊天已读、已回信，各自需要相应证据。就绪探测应有界、只读，使用与实际投递一致的已授权配置，向调用方返回稳定的原因码。多个候选或探测不完整时，保留未知状态。投递超时先查原编号，提交结果未知时避免重复唤醒。

**收信配置走通用登记表。** 客户端要收到 xdev 便条而需要改它自己的设置（钩子、放行开关、插件登记等）时，在[收信授权登记表](../src/runtime/reception_consent.py)登记一个接入器：声明每项要求的用途（只递固定便条、可恢复），提供 discover / inspect / enroll / restore。安装和升级在用户对安装的授权下逐个运行；寄信遇到新的配置目录、或学到的路线需要尚未满足的要求时，同一授权当场补上并记账；超出收信范围（凭据、提权、替收信方执行）的要求一律拒绝。Claude 是第一个接入器（[claude_reception](../src/adapters/claude_reception.py)）。

**验收到原聊天。** 先用离线契约用例覆盖未登记、重启、地址歧义和相同通知重试，再让一个已登记、保持打开的聊天空闲，由另一聊天发一封新信。记录原聊天已读与关联回复。验证无人值守时，逐步记录通知、读信和回信是否需要人操作，注明当时的权限模式和已生效的授权。要声明支持忙时插话、跨设备或进程退出后恢复，分别测对应场景。发布说明写明客户端及版本、验证过的模式、两端升级顺序和是否需要重连常驻 MCP。[契约测试](../tests/test_delivery_contract.py)

**核对已加载版本。** 升级后在原客户端调用 `xdev_who`。顶层 `reload_required: true` 表示两个已知版本不同，具体摘要见 `_mcp_runtime`。升级安装后，已有连接仍运行旧代码，可能只返回嵌套字段。在客户端 MCP 设置中重连 xdev，再调用 `xdev_who` 确认两个摘要一致。有摘要缺失时，版本是否一致仍待核实。若发信结果未确认，在发信聊天按原编号调用 `xdev_msg` 的 `status` 后再决定是否重试。

## English

**Use a version change to trigger a capability check.** A host's public version, available receivers, delivery modes and receipts inform adapter selection. Check what the running host actually exposes under the existing grant. Desktop and terminal hosts of the same version can offer different receivers. Follow the original letter ID through admission, reading and a linked reply before keeping the new method for that profile. If a public API requires authentication, use the authorization issued to xdev for that API.

**Checking the loaded release.** After an upgrade, call `xdev_who` in the existing client. A top-level `reload_required: true` means the loaded release and the active installation have different known digests. Both digests remain in `_mcp_runtime`. A running connection continues to use the code it loaded and an older one may expose only the nested field. Reconnect xdev in the client’s MCP settings, then call `xdev_who` again to verify that both digests match. A missing digest leaves the comparison unverified. For a letter whose earlier submission is uncertain, check `xdev_msg` with action `status` and the original letter ID in the sending chat before retrying.

**Choose an integration.** If the host exposes documented chat lookup and delivery tools, configure [host discovery](host-discovery.md#english). A trusted local executable can serve as a portable receiver. A built-in adapter is useful when xdev needs to maintain host-specific behavior such as version checks, restoring the original chat, or interpreting a host acknowledgement. [Portable receiver tests](../tests/test_portable_receivers.py)

**Describe the host contract.** Declare the chat ID format, delivery modes and admission evidence in the registry. The host adapter resolves the target and submits a short notice. The shared messaging layer handles the letter, its ID, the return address and linked replies. Treat the outbound mode and the return address as separate choices. Honor an explicit request for delayed delivery even when the host supports immediate delivery. [Adapter registry](../src/adapters/sessions.py) · [Delivery contract](../src/adapters/delivery_contract.py)

**Reception setup goes through one registry.** When a client must change its own settings to receive xdev notes (hooks, an admission switch, a plug-in registration), register an enroller in the [reception consent registry](../src/runtime/reception_consent.py): declare what each requirement is for (fixed notes only, reversible) and provide discover / inspect / enroll / restore. Install and upgrade run every enroller under the user's authorization of the installation; a config folder met later by a send, or a learned route with an unmet requirement, is set up on the spot under the same consent and recorded; requirements outside reception (credentials, permission escalation, acting for the recipient) are refused. Claude is the first enroller ([claude_reception](../src/adapters/claude_reception.py)).

**Verify the caller.** A new adapter may use an environment variable to suggest a local address. Before registering a receiver or exposing a chat’s unread mail count, verify that the caller belongs to that chat. A child process can inherit its parent’s chat ID.

**Proposed Channels permissions.** The current `xdev_channel_msg` tool shares one host permission across 16 actions. Separate read and reply tools would allow independent approval. Reading would take a letter ID, return its contents and record a read receipt. Replying would take the letter ID and text and use the saved return address. Both tools would verify that the notification was delivered to the bound chat. Tests should cover a read-only grant that still prompts for a reply, and confirm that a letter addressed to another chat stays unread.

**Report what each observation proves.** Tool availability, receiver registration, permission to push, queue or host acceptance, reading and replying each have their own evidence. A readiness probe should be bounded and read-only, resolve the same authorized configuration used for delivery, and return stable reason codes. Report ambiguous or incomplete observations as such. After a timeout, check the same letter ID before taking further action.

**Verify the original chat.** Cover missing registration, restarts, ambiguous addresses and duplicate notices in contract tests. Then leave an identified chat open and idle, send one new letter from another chat, and verify that the original chat reads it and replies to its ID. To verify unattended operation, record whether notification, reading and replying each required human input, along with the permission mode and approvals already in effect. Test busy chats, cross-device delivery and recovery after process exit separately before claiming support. Release notes should identify the client version, verified modes, upgrade order and any required MCP reconnect. [Contract tests](../tests/test_delivery_contract.py)

### CLI chat address hints

In a standalone Codex or Claude shell, run `xdev msg whoami`. From 1.1.5, a script relying on `CODEX_THREAD_ID` alone reports a device identity. Check the suggested address and supply its `from_args` on a chat-to-chat send. Only a manually supplied address is marked explicit. For automatic Codex receiver registration, use `xdev_msg` in the original chat through its local MCP integration. A Claude child or shared MCP process does not inherit a parent address hint.

独立终端先运行 `xdev msg whoami`。1.1.5 起，仅靠 `CODEX_THREAD_ID` 的旧脚本只显示设备身份。聊天间发信时可先核对 `cli_env` 建议的地址，再显式传入 `from_args`。接收器自动登记请在原 Codex 聊天里调用本地 MCP 的 `xdev_msg`。Claude 子代理及共享 MCP 进程不继承父聊天的地址提示。
