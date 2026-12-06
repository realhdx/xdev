# Use xdev in an AI client

**English** | [简体中文](CLIENTS.md)

Install xdev under the Windows account that will run it, then connect the client you use. In your usual chat, ask “Call `xdev_who` on the local device and tell me its name.” A tool result with the device name confirms that this chat can call xdev. [Windows installation guide](README.en.md#installation-and-pairing)

## Choose a connection

**Handing work to another existing chat?** Use `xdev_msg` whether both chats share a device or run on different ones. On first contact, check your return address with `whoami` and the destination with `preflight --to DEVICE --client APP --session CHAT_ID`. If you need an answer, send with `--intent request_reply` and keep the letter ID.

Use `status LETTER_ID` to follow the handoff. `pending_wake` confirms delivery to the mailbox, `queued` means the chat has queued the notice, `read` confirms the original chat read it, and `replied` means a linked answer is available. Mailbox delivery can be enough for an FYI. If someone needs to take over and the letter is still pending, check the authorized receiver for that exact chat, follow its adapter's activation steps if needed, then check the same letter. This catches late replies and avoids assigning the work twice. [Receiver setup and adapter conditions](README.en.md#connect-ai-tools)

For example, Antigravity can resolve an original chat within an authorized project. If its receiver is restricted to named chats, check the list for the exact destination. With permission for that chat and a task that allows delayed delivery, activate its receiver on the destination device, submit the existing letter with `xdev ai LETTER_ID --client antigravity --session CHAT_ID --queue`, then check its status from the sender. In Codex the original chat can register its own receiver with `ai --register`. [Deployment guide](AI-DEPLOY.en.md)

**Wake a chat while both sides are idle.** An addressed handoff asks the host to wake the original chat immediately. Starting with Windows Pair 1.1.2, a supported recipient can schedule a background wake for the same letter after its native receiver explicitly declines submission. Both chats can then leave the turn. For up to 24 hours the recipient rechecks the original address and its authorization. It uses the host's cold-resume capability or resumes delivery when the receiver becomes available, preserving the original immediate, queued or idle-only choice. Confirmed admission, a queued notice or an uncertain outcome suppresses another wake. A GitHub mailbox uses its already registered local host subscription. On Windows, recovery runs under the recipient’s own scheduled task and can continue after the sender disconnects from SSH. Desktop clients that require a signed-in user must wait for that user to sign in. FYIs, invitations and receipts do not enter native wake recovery.

| Client | How to connect and what has been verified |
| --- | --- |
| Desktop apps, editors and CLIs with local MCP support | Add a local stdio server named `xdev` in the client’s MCP settings. Use the Python command and arguments in the manual. Codex CLI, Antigravity App, IDE and CLI, Cursor, VS Code, Chatbox, Cherry Studio, GitHub Copilot CLI and Kimi Code each listed all seven tools in a client test. The three Antigravity clients share a configuration. Check the one you use. [Command and arguments](README.en.md#connect-ai-tools) · [Clients with a configuration script](AI-DEPLOY.en.md#connect-clients) |
| OpenCode, Claude Code, CodeBuddy and Gemini CLI | Use the same stdio setup. The clients confirmed the connection with `opencode mcp list`, `claude mcp get xdev`, `codebuddy mcp get xdev` and `gemini mcp list`, respectively. Gemini CLI also checks whether the workspace is trusted. |
| Claude Code in a standalone terminal · incoming Channels messages | Tested on Windows with Claude Code 2.1.336, xdev 1.1.2 and channel plugin 0.1.0. With the development channel enabled, incoming mail woke the idle chat. In default permission mode, **without an allow rule**, reading and replying each required approval. **With a project-local allow rule for `xdev_channel_msg`**, both ran unattended. The rule covers all 16 mailbox actions, including sending new mail, forwarding and recall. [Claude Code Channels reference](https://code.claude.com/docs/en/channels-reference) |
| Claude Code in a standalone terminal · resuming after a restart | After an upgrade from 2.1.336 to 2.1.337, the tester resumed the same chat with `--resume` and confirmed the development channel again. The project-local mail tool rule remained in effect. Once the chat was idle, a new letter woke it, and it read the letter and replied to its original ID unattended. Mid-turn delivery and Channels delivery in the embedded Desktop Code chat remain unverified. |
| Kimi Work | Use the built-in Plugin Builder to create a personal plugin with the Windows stdio command and arguments above. Install it from **Plugins → Personal**. In tests, Kimi Work enabled the plugin, and a direct call using its launch configuration returned a result from `xdev_who`. Try that call in a Kimi chat as well. Each user creates their own plugin. [Kimi personal plugin guide](https://www.kimi.com/help/plugins-and-skills/create) |
| Doubao Work and Doubao desktop clients with local skills | Copy the bundled `integrations/skills/xdev-local` directory into `agent_mode/workspace/.user_skills/` in the active workspace. Look for **Xdev Local** in the skill manager. Doubao Work listed the skill in testing. It uses the Windows `xdev.cmd` launcher, so try it in a chat that can run local commands. [Bundled skill](../integrations/skills/xdev-local/SKILL.md) · [Doubao skill installation guide](https://docs.volcengine.com/docs/agent-toolkit/force-skill-installation-guide?lang=zh) |

**Assistants in WSL** can reuse the Windows installation and its device pairing through Windows interoperability. Try the following in an Ubuntu Bash shell. The Windows package leaves installation of an `xdev` command inside the distribution to the user.

```bash
powershell.exe -NoProfile -Command '& "$env:LOCALAPPDATA\CrossDeviceCollab\xdev.cmd" who'
```

## The client shows a connection, but the chat cannot use it

- **The old tools still appear after an upgrade.** Reconnect the xdev server in the client, then ask the chat to call `xdev_who`. Its `_mcp_runtime.pinned_release` and `active_release` should match. This version’s seven tools include `xdev_surface`. If the client has a tool allowlist, check whether it includes that entry.
- **Antigravity still shows the old version after reopening a window.** Multiple windows can share a background process. Reconnect xdev from **MCP Servers → Reconnect**, then call `xdev_who` to verify the release and `reload_required=false`. The incoming chat sidecar has its own launcher. [Deployment guide](AI-DEPLOY.en.md)
- **The client asks for sign-in, a model or permission.** Complete the step in that client. Check whether the chat extension and MCP are enabled for the current project. LM Studio also requires its own access token when calling a configured MCP plugin through its API.
- **A window control is missing.** `SURFACE_REMOTE_DISABLED` means the receiving device has not granted that level of window access. A snapshot marked `truncated: true` contains only part of the control tree. The app’s own command or tools page may report the state you need. [Read pages and windows](README.en.md#read-web-pages-and-application-windows)
- **You want incoming mail to wake the original chat.** Send a test letter with a short subject between two named chats. Confirm that the recipient chat reads the letter and replies to the original. To test idle wake-up, let the recipient go idle first. To test delivery during a turn, check whether the message enters the current turn. Tests have confirmed addressed round trips in Codex, DeepSeek Harness, OpenCode and a supported Claude Desktop engine. WorkBuddy completed a round trip with help in the foreground. The Gemini and Doubao web apps did so through browser handoff. [Delivery modes by client](README.en.md#which-clients-can-notify-an-existing-chat)

## When a receiver changes

Start with `xdev msg status <original-letter-id>`. Inbox delivery, host admission, reading and a linked reply each have their own evidence. If a warning includes `receiver_check`, check which end it names. Run the returned `ai --check` arguments on that device for that chat. Where host version, process or chat evidence is unavailable, the field reads `unobserved`. The other end only needs the diagnostic summary.

- A temporary choice applies to one chat. To become the local default for an adapter and configuration scope, a candidate needs three distinct letters accepted in succession across at least two chats or receiver instances. If the host returns to an earlier configuration, its previous recipe can qualify again on fresh evidence. Rechecking an old receipt adds no weight. A local operator may also select a recipe permanently after confirmed host admission.
- While a write has no confirmed receipt, follow the existing letter ID. Use the suggested local recheck only after a confirmed pre-write failure has been corrected. It preserves the original recipient, profile and queue choice. Remote messages cannot select a local recipe policy.
- Claude’s official Channels route requires an enrolled receiver in that exact chat and a letter that explicitly permits queueing. A CLI receipt says nothing about a separate Desktop window. Antigravity can wait briefly for a delayed host record. An inconclusive result retains the same identifier.
- Other clients can use existing adapters or register a documented receiver for the original chat. For an unfamiliar failure, inspect the reported stage, the host’s published receiver settings and supported placements, then verify one addressed test letter. [Custom adapters](../design/host-discovery.md)

When the official Claude receiver is a fallback, the sender may only be able to confirm its registration. The receiving device checks the original chat’s configuration to determine whether the letter can use it.

On the receiving PC, `receiver_root_unverified` means xdev has yet to confirm which configuration directory the original Claude chat uses. The chat may already be online. For a chat opened by a custom launcher, run `xdev ai --check --client claude --session CHAT_ID --claude-home CONFIG_DIR` on that PC. Use the directory from the original chat’s launch settings and preserve the letter’s delivery mode (add `--queue` for a queued letter). If the launcher rotates directories, the delivery process also needs the current directory; it can use `XDEV_CLAUDE_HOME` or `CLAUDE_CONFIG_DIR`. Check the same letter ID afterward.

Antigravity can reuse a successful readiness check for the same authorized chat for 15 seconds within one sidecar. Use `ai --check` for a fresh reading. Sending a letter still checks its target against the current grant.

Authenticated cross-network delivery reports can carry a compact diagnostic. A store-only GitHub mailbox first confirms intake. Follow the original letter for later gateway admission, reading or a reply.

**How long does xdev remember a delivery preference?** Each client keeps one current preference per configuration scope, even after six months of inactivity. Up to three previous recipes remain eligible for 180 days after their last use. A scope can also keep two candidates for up to 30 days without a new admission, plus 64 expiring chat-specific exceptions. Activity in one client cannot evict another client’s current preference.

On the receiving device, run `xdev recipe list --client claude` to see labels, counts and limits. Use `xdev recipe retire LABEL --client claude` to take a listed recipe out of automatic selection. Use `xdev recipe reopen LABEL --client claude` to let it qualify again on fresh evidence. Replace `LABEL` with the exact name shown by `list`.

From an AI chat, use the `recipe-list` action of `xdev_msg` with `["--client", "claude"]` for the same inventory, or `recipe-scopes` with an empty argument list for local scopes. Changes require the receiving device’s local CLI.

Each scope keeps up to 2,048 recent pieces of learning evidence for 180 days. Adapters must identify host confirmations of an earlier delivery as replays. Beyond the retention window, an arbitrary letter ID alone cannot establish whether it was seen before. Learning capacity is separate from mailbox retention and the records of delivery or reading.

This version admits new scopes up to a limit of 64 and preserves scopes created by older versions. When full, run `xdev recipe scopes` to find a discontinued scope. After inspecting it, use `xdev recipe release PRIMARY --client CLIENT --scope SCOPE` to clear its learned history. Supply its current primary label. Release refuses a scope with an active chat exception or an explicit retirement.

Undated records from older versions get a grace period starting at migration. Expired recipes leave selection immediately, and the next write in their scope reclaims storage. SQLite can reuse freed pages while the file stays the same size. Pairings, original letters and chat registrations have their own stores.
