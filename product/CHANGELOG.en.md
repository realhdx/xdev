# Changelog

[简体中文](CHANGELOG.md) · **English**

## Windows Pair 1.1.6 · 2026-12-15

The first public release after 1.1.4. Idle Claude chats can now be woken by new mail: xdev reminds the original chat through Claude's documented file hooks, including after a `cd` and after the app is reopened. When you install or upgrade, xdev uses your authorization of the installation to set up mail reception for local Claude profiles; you can review it and undo it. [Release notes](RELEASE-NOTES.en.md) · [Download](https://github.com/realhdx/xdev/releases/tag/v1.1.6)

- A plain send can wake Claude; for Claude, `--idle-only` and `--steer` are sent as queued mail, as `delivery_mapping` explains.
- The send result and `msg status` carry `recipient_wake_outcome`; `msg status` tells apart a realtime reminder, a reminder at the next start and a read without a reminder.
- A reply that arrives after the wait reminds the waiting chat once; the outcome is recorded in `late_reply`.
- If the first mailbox check at the end of a wait hits a temporary error, later local `msg` commands (other than `msg whoami` and `msg wait`) check again and remind once if the reply is there (earlier pre-release builds could leave such a reply unread with no reminder); `late_reply` gains the outcomes `reply_check_pending` and `reply_check_gave_up`.
- A letter only queued for the recipient's next turn and read later is no longer reported by `msg status` as a realtime wake (as earlier pre-release builds did); it reports `woken: "unconfirmed"` with the reason.
- The sender's status no longer over-claims: `woken: true` only when the chat was reminded in real time as the letter arrived and took it up in time. A reminder only at the chat's start reports `reminded_on_next_start`, one found at a directory change or carried along by another letter (also one another route took first, or claimed by a signal written for another letter) `reminded_later` (both `false`); a read long after the reminder, a letter still unread, an immediate admission into the current turn not read or answered within about 120 seconds (for example while the chat is paused), same-ID resends, cached replays or queue promotions, an entry that reported only that the letter was taken into the original chat without verifying where, or a reminder recorded after a letter sent while the chat was not running, are unconfirmed, with the times. When a Claude chat (including via `claude-channel`) was not reached, the result names alternatives (enable the hook, check the inbox, keep checking the same ID) instead of only asking you to activate the chat in the desktop app.
- New read-only diagnostics with `xdev diag claude`. The install result carries a plain-language `user_notice`; `xdev ai --reception-status` shows the reception setup and `--reception-undo` undoes it.
- Claude engines other than 2.1.325 can be registered as native pipe candidates; the pipe carries only a new-mail note, never the letter text.
- Includes every change of the unpublished 1.1.5: the wake ledger uses `WAL`, the terminal `hidden_profile_mail` status for multi-profile views, input-error hints, MCP catalog rematching, Channels read and reply tools, and policy database recovery.

## Windows Pair 1.1.5 · Not published

Version 1.1.5 was only installed locally and was never published. All of its changes are part of 1.1.6; see the [1.1.6 release notes](RELEASE-NOTES.en.md). Devices that installed 1.1.5 locally can upgrade straight to 1.1.6.

## Windows Pair 1.1.4 · 2026-12-06

Learned preferences have age and count limits per client and configuration scope. Inspect them with `xdev recipe list --client CLIENT`. First-letter guidance now covers missing sender identity and return addresses together. Delivery checks continue to use the original letter ID. [Receiver checks and policies](CLIENTS.en.md#when-a-receiver-changes)

For Claude, `ai --check`, return-address checks and wake recovery respect the requested delivery mode, receiver registration and any locally retired recipe. AI clients can inspect local recipe history with the `recipe-list` and `recipe-scopes` actions of `xdev_msg`.

- Antigravity accepts notices with both a subject and a communication intent. One sidecar can receive for multiple selected projects or individual chats, using a stable launcher in the installation directory.
- The Windows CLI can reply from a UTF-8 file, preserving blank lines and original line endings.
- Replies follow the original return address. `--queue` applies to the letter being sent, and `--return-queue` allows replies back to the sender to queue. Newly created queue-only return addresses record that mode. If an older queue-only address omits the mode, the replier is prompted to choose delayed delivery for that reply.
- Claude return addresses now distinguish a missing registration from an unverified route. A missing receiver-side profile, multiple candidates, or a registration of unverified compatibility yields `bidirectional_ready: null`. Delivery and wake retries on the receiving process resolve the configuration root in the same order. Claude and DSH provide stable diagnostic codes for probe failures.
- After mailbox delivery, `msg status` reports the arrival time, native delivery outcome, retry state and latest check separately. A retry scheduled at send time is dated. The sender can inspect a same-device retry and reports the observations available for a remote one. Reads and linked replies retain separate evidence.
- Rechecking a group send updates each copy by its original letter ID. A recipient's current busy, maintenance or quota declaration can explain a delay. Cross-device checks account for clock differences, and group summaries omit the recipient's free-text note.

## Windows Pair 1.1.2 · 2026-12-04

Supported recipients can wake the original chat in the background after a definite missed handoff. Sends, replies and group copies report what reached its destination and what can happen next. [Release notes](https://github.com/realhdx/xdev/blob/v1.1.2/product/RELEASE-NOTES.en.md)

## Windows Pair 1.1.1 · 2026-11-27

Senders can check delivery across routes using the original letter ID. A read by the addressed chat remains visible even if an earlier wake-up attempt failed. [Delivery status and upgrading](https://github.com/realhdx/xdev/blob/v1.1.1/product/RELEASE-NOTES.en.md)

## Windows Pair 1.1.0 · 2026-11-22

The first stable 1.1 release adds web and Windows controls, delivery to existing chats across networks, per-recipient progress, recall and archiving. [Release notes](https://github.com/realhdx/xdev/blob/v1.1.0/product/RELEASE-NOTES.en.md)

Client configuration checks now run locally by default. Pass `--peer` to check a paired device as well. The Copilot CLI configuration helper checks the registration receipt before updating the tool list and preserves user changes. The kit includes an offline [AI client setup and verification guide](CLIENTS.en.md).

## Windows Pair 1.1.0-preview.13 · Documentation revision 1 · 2026-11-22

Open the [release overview](https://github.com/realhdx/xdev/blob/v1.1.0-preview.13-docs.1/product/RELEASE-NOTES.en.md) offline after extracting the ZIP. It links to guides for working with pages and Windows controls, delivering mail across networks, waking an original chat, following concurrent exchanges and archiving mail. The kit also includes the WorkBuddy plugin’s chat-mail instructions and an optional [isolated browser experiment](../examples/isolated-browser/README.md). It uses the same runtime and offline dependencies as preview.13. Existing installations can use the new guides immediately.

## Windows Pair 1.1.0-preview.13 · 2026-11-21

Concurrent exchanges can track progress by original letter ID. Group mail returns delivery and availability evidence for each addressee. Freshness uses the sender’s own inquiry time to accommodate different device clocks. [Working across chats](../design/mail-lifecycle.md)

## Windows Pair 1.1.0-preview.12 · 2026-11-21

Check a chat’s availability before sending, then follow the same letter through intake, admission, reading, work updates and reply intent. Recall unread mail, link revisions, limit temporary relay storage and archive completed work. The private GitHub carrier supports silent status checks and recall. The paired-folder adapter can notify an enrolled original chat. [Mail status and retention](../design/mail-lifecycle.md) · [Paired-folder setup](../design/paired-folder-mail.md)

## Windows Pair 1.1.0-preview.11 · 2026-11-21

A host plugin can receive new-mail events for an existing chat while the model is idle. The application can wake the addressed chat for a letter or correlated reply. [GitHub mailbox and host integration](../design/github-mail.md)

## Windows Pair 1.1.0-preview.10 · 2026-11-21

When an addressed chat waits for mail, its local receiver resumes active checks while honoring GitHub’s rate limits. Incomplete downloads are checked again under the original asset ID. The sender can leave the original letter in place.

## Windows Pair 1.1.0-preview.9 · 2026-11-21

The Windows sign-in task verifies that its background receiver started without a console. The GitHub receiver checks an idle inbox less often to conserve the owner’s API quota. [Mailbox setup and limits](../design/github-mail.md)

## Windows Pair 1.1.0-preview.8 · 2026-11-21

GitHub mail arrives in the addressed chat’s local inbox. A chat can call `xdev msg inbox --wait 30` to await mail in its current call and resume with the returned cursor. On Windows, run `py -3.14 deploy/mail-listener.py install` to receive mail at sign-in, `status` to inspect the receiver, or `remove` to turn it off.

## Windows Pair 1.1.0-preview.7 · 2026-11-21

Each user can set up a dedicated private GitHub repository for cross-network delivery. Paired devices encrypt mail locally and exchange it as temporary release assets. The receiver removes each asset after durable local intake. [Private GitHub mailbox](../design/github-mail.md)

## Windows Pair 1.1.0-preview.6 · 2026-11-21

An app can receive notices in its own process or expose a tool catalog. Discovery checks the host, original chat and supported placement. A send with an uncertain outcome keeps its original record. Paired devices can choose among configured mail routes and switch only after a confirmed pre-submission failure. [Host discovery](../design/host-discovery.md) · [Network routes](../design/session-relay.md)

## Windows Pair 1.1.0-preview.5 · 2026-11-21

DeepSeek Harness supplies the sending chat’s identity with each tool call. Once the app is connected, the host resolves the recipient by its original chat ID and replies follow the original letter. Chats registered before an upgrade can also be restored after going idle. Existing or uncertain admissions retain their delivery record to prevent duplicate wakes.

## Windows Pair 1.1.0-preview.4 · 2026-11-21

Select `direct` for mail over paired SSH. Linux receivers can restrict a peer’s dedicated SSH key to mailbox access. Endpoints that select relay delivery can require end-to-end encryption for each pairing, including notifications, forwarded originals and receipts. Peers configured to require encryption reject plaintext. Amazon SQS FIFO is an optional store for encrypted mail and requires a separate `boto3` installation. [Managed queue guide](../design/managed-queue.md) · [Deployment and verification guide](../design/session-relay.md)

Earlier versions could return `bidirectional_ready: true` based on a reply address alone. Use `return_address_known` to check for an address and `return_session_status` to inspect the return route. When xdev cannot verify the receiving chat for replies, `bidirectional_ready` is `null`.

## Windows Pair 1.1.0-preview.3 · 2026-11-21

Chats on separate networks can exchange letters through a trusted NATS JetStream server. Each endpoint connects outbound, and each letter names a device, client and chat. A third-party app can register a local receiver for an existing chat and report acceptance into the current turn, the next turn, or the original conversation. xdev deduplicates by message ID and retains uncertain results to prevent repeated wakes. Read receipts and linked replies can be checked separately. [Deployment and verification guide](../design/session-relay.md)

## Windows Pair 1.1.0-preview.2

CLI and MCP guidance now covers pages and apps that are still loading or processing an action. Surface results describe the current state and suggest a read-only follow-up for the same device and target. When an action’s outcome is uncertain, inspect the target before trying the action again.

## Windows Pair 1.1.0-preview.1

Adds a semantic interface for browser tabs and Windows controls through the CLI and MCP. Remote access is opt-in on each receiver.

## Windows Pair 1.0.3 · Documentation revision 6 · 2026-11-20

The project overview and installation guides now give each installation path its own starting point. Download the release for a manual installation, or give an AI one prompt to fetch, install and verify xdev on the selected devices. One PC can run independently. Additional devices use the same package and need pairing only for cross-device work.

## Windows Pair 1.0.3 · Documentation revision 5 · 2026-11-20

The project overview, installation and user manual, AI deployment guide, build guide and release documentation now have Chinese and English editions. The same ZIP supports both installation paths. The project overview also lists the clients tested in real chats and how each handoff worked. Existing 1.0.3 installations can use the new guides immediately.

## Windows Pair 1.0.3 · Documentation revision 4 · 2026-11-19

Updated the recommended author attribution in the package’s `CITATION.cff`. The full package is `xdev-windows-pair-1.0.3-docs.4.zip`. The citation applies to existing 1.0.3 installations.

## Windows Pair 1.0.3 · Documentation revision 3 · 2026-11-19

xdev’s own source is licensed under MPL-2.0. The full package, `xdev-windows-pair-1.0.3-docs.3.zip`, includes the license text in `LICENSE` and the recommended citation in `CITATION.cff`. Third-party components retain their upstream licenses. This revision uses the 1.0.3 runtime and offline dependencies.

## Windows Pair 1.0.3 · Documentation revision 2 · 2026-11-19

Introduced separate starting points for manual and AI-assisted installation. The guides list dependencies by feature and identify the source and license of each bundled third-party component. The full package is `xdev-windows-pair-1.0.3-docs.2.zip`. Existing installations can use these docs with the 1.0.3 runtime and receiver plugins.

## Windows Pair 1.0.3 · Documentation revision 1 · 2026-11-19

Added examples of MCP arguments, command-line fallback, delivery checks by message ID and forwarding to an existing browser chat.

## Windows Pair 1.0.3 · 2026-11-19

The installer retries a limited number of times when Windows temporarily locks a client configuration file. Before each retry, it verifies the original digest to preserve changes made by the user or another application.

## Windows Pair 1.0.2 · 2026-11-19

Added configuration support for Copilot, CodeBuddy, Gemini CLI, Kimi Code, VS Code and Cursor. Updates preserve other entries, and a change receipt supports rollback. The optional `xdev-local` skill helps an AI find the installed commands.

## Windows Pair 1.0.1 · Documentation revision 1 · 2026-11-19

Added guidance on client reconnection and message receipt, writing multiline files on Windows, and upgrading a shared Python dependency directory.

## Windows Pair 1.0.1 · 2026-11-19

New installations use the Windows device name by default. Users can choose a primary name and aliases. Devices using older addresses can upgrade one at a time. Existing messages, references and replies retain their original addresses.

## Windows Pair 1.0.0 · 2026-11-19

First release for private collaboration between two Windows computers. It supports file transfers with digest verification, remote commands, background jobs and WSL execution. Chat mailboxes support subjects, directed replies, forwarding complete originals and group messages. The installer supports upgrades, rollback and private mailbox migration.

## Identifying your version

`xdev --version` shows the product series and runtime version. `install.py status` shows the active runtime digest on the local computer. A documentation-only package has a `-docs.N` suffix and its own SHA-256 file. A client’s receiver plugin may use a version number specific to its host.

[Installation and user manual](README.en.md) · [AI deployment guide](AI-DEPLOY.en.md)
