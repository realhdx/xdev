# xdev Windows Pair

**English** | [简体中文](README.md)

xdev lets AI chats send messages to one another and reply to the original sender. The same CLI and MCP tools also handle files and jobs. The chats can share a Windows device or run on different devices that have been paired.

This guide covers `windows-pair` 1.1.6. [AI client setup and checks](CLIENTS.en.md) · [What's new](RELEASE-NOTES.en.md) · [Changelog](CHANGELOG.en.md)

Use [web pages and Windows application windows](#read-web-pages-and-application-windows) to gather material, then send a passage with its source and a question to the chat that needs it. The included guides cover [finding the original chat](../design/host-discovery.md), [waking an idle chat](../design/paired-folder-mail.md), [concurrent handoffs](../design/mail-lifecycle.md) and [archiving and restoring letters](../design/mail-retention.md). The WorkBuddy plugin also includes [instructions for reading and replying in the addressed chat](../integrations/workbuddy/skills/xdev-session-mail/SKILL.md).

Select `direct` to send mail over a paired SSH connection. For store-and-forward delivery, both endpoints can require end-to-end encryption for their pairing and send ciphertext through a relay of your choice. Third-party apps can register their own chat addresses. [Windows and Linux messaging guide](../design/session-relay.md) · [Store encrypted mail in Amazon SQS](../design/managed-queue.md)

Check a chat’s availability before sending, then follow the same letter through intake, admission, reading, work updates and reply intent. Recall unread mail, link revisions, limit temporary relay storage and archive completed work. The private GitHub carrier supports silent status checks and recall. The paired-folder adapter can notify an enrolled original chat. [Mail status and retention](../design/mail-lifecycle.md) · [Paired-folder setup](../design/paired-folder-mail.md)

Use `xdev help choose` to pick a local tool, a chat, a remote file operation or an interface. Request only the syntax you need, for example `xdev help msg send`.

## Choose one installation method

- **[Install manually](#installation-and-pairing).** Obtain the release ZIP and matching checksum, then install on your selected Windows devices. Configure SSH for remote file access or command execution.
- **[Ask an AI assistant to install xdev](AI-DEPLOY.en.md).** Send the line below to an assistant with access to the target PCs.

```text
Download the xdev Windows Pair 1.1.6 package and its matching .sha256 checksum file from https://github.com/realhdx/xdev/releases/tag/v1.1.6, then follow the included AI deployment guide to install or upgrade xdev on the Windows devices I specify and verify the result.
```

## Requirements

| What you want to do | What you need |
| --- | --- |
| Work with local files, commands and mail | Windows x64, 64-bit CPython 3.14 and Windows PowerShell. Install the interpreter in an ASCII-only path such as `C:\Python314\python.exe`. Working directories and device names can contain Chinese characters. The base CLI uses the Python standard library. |
| Transfer files and run commands between devices | A LAN or private network that connects the two devices, an OpenSSH client on the initiating device, and OpenSSH Server with SFTP on the receiving device. For two-way operation, configure both roles on each PC. |
| Call local tools from an AI client | Clients that can run local commands can use the CLI directly. Clients that support local stdio MCP can load seven tools. The default installer uses pip to install the pinned third-party Python dependencies bundled in the ZIP and can run offline. |
| Use optional features | Windows background jobs use Task Scheduler and `pythonw.exe`. WSL commands need a distribution registered on the target PC. WSL background jobs also need `python3` and `wslpath` inside that distribution. To use the optional JetStream message broker, supply a NATS server. |

The xdev team's software and scripts are licensed under MPL-2.0. The package root includes the full license in `LICENSE` and the recommended authors and version in `CITATION.cff`. Bundled dependencies retain their own licenses. [Third-party components](AI-DEPLOY.en.md#third-party-components)

## Installation and pairing

### 1. Choose a device name and pair devices if needed

Run `hostname` to see the Windows computer name. xdev uses it by default. Use `--name` to choose a different name or `--alias` to add an alias. Use `local` to address the current device. **The device's primary name is its xdev address. The SSH alias identifies the account and network address to connect to.** For example, you can name a device “Lab” in xdev and connect to it through `lab-ssh` in your local SSH configuration.

**Configure SSH for remote file access and command execution.** On the initiating PC, set `Host`, `HostName` and `User` for the other computer in `~/.ssh/config` and configure public-key login for that account. On the first connection, compare the displayed host-key fingerprint with the one obtained from the other PC. Windows offers OpenSSH as an optional feature. Microsoft documents how to enable the service and configure user keys. [Install OpenSSH](https://learn.microsoft.com/en-us/windows-server/administration/openssh/openssh_install_firstuse) · [Configure key authentication](https://learn.microsoft.com/en-us/windows-server/administration/openssh/openssh_keymanagement)

Run these tests on the initiating PC in PowerShell under the account that will use xdev. For two-way access, repeat in the other direction. Replace `lab-ssh` with the SSH alias for the other PC. The first command should report Python 3.14.x on the other PC. The second should display its SFTP working directory. Both should run without prompting.

```powershell
ssh -o BatchMode=yes -o StrictHostKeyChecking=yes lab-ssh "python --version"
"pwd" | sftp -b - -o BatchMode=yes -o StrictHostKeyChecking=yes lab-ssh
```

### 2. Verify and extract the release

Download `xdev-windows-pair-1.1.6.zip` and its matching `.zip.sha256` checksum file from the [Windows Pair 1.1.6 release](https://github.com/realhdx/xdev/releases/tag/v1.1.6) (use the same archive for all selected PCs). Run the following in PowerShell from the downloads directory on each target PC. If the `py` launcher is unavailable, replace `py -3.14` with `& 'full path to the interpreter'`.

```powershell
$zip = (Resolve-Path '.\xdev-windows-pair-1.1.6.zip').Path
$expected = ((Get-Content -LiteralPath ($zip + '.sha256') -TotalCount 1) -split '\s+')[0]
if ((Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash -ine $expected) { throw 'Release archive verification failed' }
$kit = Join-Path (Split-Path $zip) ([IO.Path]::GetFileNameWithoutExtension($zip))
if (Test-Path -LiteralPath $kit) { throw 'Choose a new extraction directory' }
Expand-Archive -LiteralPath $zip -DestinationPath $kit
Set-Location -LiteralPath $kit
py -3.14 -I -B -X utf8 verify.py .
if ($LASTEXITCODE -ne 0) { throw 'Package file verification failed' }
```

### 3. Install under each user's account

**Local use.** Run this command under the target user's account. It installs into `%LOCALAPPDATA%\CrossDeviceCollab` by default and includes the CLI and local MCP support. Use `local` as the target. Add `--cli-only` if you only need the CLI.

```powershell
py -3.14 -I -B -X utf8 install.py install --expect-current none
```

**Cross-device access.** This example pairs “Study” and “Lab” for two-way access. Replace the names and SSH aliases with yours. To keep the Windows name, omit `--name` on that PC and use its Windows name as the value of `--peer` on the other PC.

```powershell
# Run on the study PC
py -3.14 -I -B -X utf8 install.py install --expect-current none --name Study --peer Lab --peer-ssh lab-ssh
# Run on the lab PC
py -3.14 -I -B -X utf8 install.py install --expect-current none --name Lab --peer Study --peer-ssh study-ssh
```

Installing or upgrading the default root lets xdev, under your authorization of the installation, set up local AI clients (for now, every Claude config folder) to receive xdev notes: fixed notes only, reversible, recorded. The result's `user_notice` says in plain words what changed, why the risk is low and how to undo it; pass `--no-reception-setup` to opt out, see the record with `xdev ai --reception-status`, and undo everything with `xdev ai --reception-undo` (it restores only what xdev wrote and that still holds xdev's value; values you set yourself since are kept). Claude chats that were already running during the install or upgrade must be reopened once (close and open again, or resume) before xdev can wake them; their mail still lands in the inbox and is reminded when they reopen. [Details](AI-DEPLOY.en.md#install-or-upgrade)

If xdev is already installed, follow [Upgrade, rollback and migration](#upgrade-rollback-and-migration) directly (without `--rehearsal`). To bring over an existing mailbox, restore its backup before receiving messages; to rehearse in an isolated folder without touching your regular installation, see [Single-PC isolated rehearsal (optional)](#single-pc-isolated-rehearsal-optional).

### 4. Verify the installation

On each installed device, `--version` should report `xdev 1.1.6 (windows-pair)`, `who` should return the local identity, and `status` should report `active_verified: true` with `active` matching `runtime_sha256` in `release.json`. Use the stable `xdev.cmd` entry point for daily work. Keep the extracted directory for maintenance.

```powershell
$xdev = Join-Path $env:LOCALAPPDATA 'CrossDeviceCollab\xdev.cmd'
$peer = 'local'   # The following examples use this PC by default
& $xdev --version
& $xdev who
py -3.14 -I -B -X utf8 install.py status
```

To verify a configured SSH pairing, set `$peer` to the other device's primary name and run `& $xdev who --host $peer` to check its identity. For two-way access, verify the reverse direction from the other device.

## Files and jobs

These examples use `$xdev` and `$peer` from the previous step. Replace `D:\Shared` with an existing directory on the target PC that the account can write to.

| Task | PowerShell example |
| --- | --- |
| List a directory | `& $xdev file ls --host $peer --path 'D:\Shared'` |
| Send a file | `& $xdev file push --host $peer --local '.\input.csv' --remote 'D:\Shared\input.csv' --no-overwrite` |
| Verify contents | Run `& $xdev file stat --host $peer --path 'D:\Shared\input.csv' --with-sha256` and compare the result with `Get-FileHash .\input.csv -Algorithm SHA256` on the source PC. |
| Retrieve a file | `& $xdev file pull --host $peer --remote 'D:\Shared\result.csv' --local '.\result.csv' --no-overwrite` |
| Update a file conditionally | Read the remote digest, then use `file push --base-sha256 original-sha256` to write the edited file back. The write stops if someone else changed the file. |
| Run a command | Use `& $xdev exec --host $peer -- hostname`. If the other PC has Ubuntu installed, try `& $xdev exec --host $peer --wsl Ubuntu -- uname -s`. |
| Start a background job | `& $xdev job start --host $peer -- python --version` returns a job ID. Check its status with `job status --host $peer job-id` and its output with `job log --host $peer job-id`. |

To create a multiline file, save its contents locally as UTF-8, then run `& $xdev file create --host $peer --path 'D:\Shared\notes.txt' --content-file '.\notes.txt'`. Through MCP, you can also pass the full multiline text to `xdev_file` as a single `--content` argument. Add `--help` to a subcommand to see all its options.

## Send mail to a specific chat

A recipient address combines **the device's primary name, the client identifier and the existing chat ID**. For clients with separate configuration directories, the address can also specify the profile. A device mailbox can hold messages for other programs. For an AI to act on a message immediately, address an existing chat that supports receiving it. Run `& $xdev ai --capabilities` to see which delivery modes each receiver supports in this release.

Run this example in the sending chat. Supported hosts supply its identity and return address automatically; if the host cannot identify the chat, add its verified `--from-client` and `--from-session` to the send command. `opencode` identifies the receiving client. Set `$chat` to the actual chat ID in that client and give the message a short subject. `preflight` checks the target chat and its last reported status without sending anything. Add `--intent request_reply` when you expect an answer; `recipient_wake_outcome` on the send result and `msg status` reports whether the chat was woken, why, and whether xdev will retry automatically (`none`, `scheduled`, `on_next_start`, `on_receiver_change` or `check_same_id`). `woken: true` means only that the chat was reminded in real time when the letter arrived and took it up in time (with `wake_route` and `announced_at`); a reminder at the next start is `false` (`reminded_on_next_start`), a later reminder is `false` (`reminded_later`), and a letter read long after its reminder, or still unread, is `"unconfirmed"` with both times. When a Claude chat was not reached this time, `follow_up.next` and `follow_up.alternatives` name the alternatives: the commands to enable the file hook or the wait hook on the receiving device, the command for the chat to check its own inbox, and checking the same ID again. The full list of reasons is in the [client notes](CLIENTS.en.md).

Add `--wait-reply 60` to the initial message to wait for a reply during the same call. A reply that arrives after the wait reminds the sending chat once through its own wake route (Claude: the xdev hook; Codex: its queue), recorded under `late_reply` in `msg status <original-id>`: `delivered` means the route confirmed it (for Codex only a confirmed `queued`/`already_queued`), `not_submitted` means nothing was handed over and gives the reason, `unknown` means the hand-over result is not known: check the same ID and do not resend; `failed` means the reminder was not confirmed and `outcome` says why (such as `error`, `chat_not_ready` or `already_read`; `error` means the reminder failed on the way, and if that happened after the hand-over the reminder may still have arrived; a Codex reply that was recalled is also recorded as `chat_not_ready`); it is not retried, and an unread reply can be fetched with `msg wait --reply-to <original-id>`. If the waiting process exits unexpectedly, the next local `msg` command gives that one reminder. If the mailbox check at the end of the wait hits a temporary error, `late_reply` shows `reply_check_pending` (reason `reply_lookup_failed`); later local `msg` commands check again and remind once if the reply is there. If 4 checks fail, it shows `reply_check_gave_up` (`next: check_inbox`); later local `msg` commands still look about once a minute, and `msg wait --reply-to <original-id>` gets the reply at once. The check's record is `state\late-replies.scan` under the install root: its modification time is the time of the last check, and it holds at most two numbers, the row the check got to. Here a local `msg` command does not include `msg whoami` or `msg wait`.

```powershell
& $xdev msg whoami
$chat = '<target-chat-id>'
& $xdev msg preflight --to $peer --client opencode --session $chat
& $xdev msg send --to $peer --client opencode --session $chat --intent request_reply --subject 'Check export row count' --text 'How many data rows does the exported file contain? Please reply to this letter.'
& $xdev msg status '<message-id>'
```

In the **receiving chat**, use the ID from the notification to read the message and reply. The reply follows the return address on the original message.

```powershell
& $xdev msg read '<message-id>'
& $xdev msg reply '<message-id>' --text 'The export contains 12 data rows.'
```

From the local Windows command line, use `--text-file` to send, forward or reply from a UTF-8 file. For example, `msg reply message-id --text-file .\reply.txt` preserves blank lines and trailing newlines. In MCP, DeepSeek Harness and Channels mail tools, pass the body or forwarding comment inline with `--text`. It can span multiple lines.

- **Forward and quote.** Use `msg forward message-id --to device --client client --session chat-id --text 'Additional comments'` to include the complete original. The new recipient can use `msg reply` to reply to the forwarder or add `--audience original-author` to send a separate reply to the original author.
- **Send to several chats.** Add recipients to the initial message with `--also device client chat-id`. xdev tracks each recipient's read status and replies separately. Use `--audience all` to reply to everyone in the discussion. Transfer external files referenced in the body separately with `file push`.
- **Check delivery.** In the receiving chat, search by subject with `msg inbox --subject 'export' --as-client <client> --as-session <chat-id>`. A device inbox entry confirms storage. `current_turn_accepted` confirms that the client accepted the message into its current turn. Confirm that the receiving chat processed the message by checking its read receipt and linked reply. If delivery is queued, times out or has an unknown outcome, look up the original message ID. Both the default `msg inbox` and `--unread-only` leave out xdev's own wake notices that need no action (the recovery window ended, `expired`, or the original letter was read or recalled since); a parked notice for a still-unread letter, business notices and late replies stay listed. Add `--include-notices` to list them too; `msg status <original-id>` also shows them under `xdev_notices`. `--wait` and `--until-mail` count no receipt as new mail.

## Connect AI tools

Assistants that can run local commands can use `xdev.cmd`. In an app that supports local stdio MCP, add a server named `xdev`, enter the values below and reconnect the server.

| Field | Value |
| --- | --- |
| Command | The full path to the Python 3.14 interpreter. Find it with `py -3.14 -c "import sys; print(sys.executable)"`. |
| Arguments | The six arguments, in order, are `-I`, `-B`, `-X`, `utf8`, the **expanded absolute path** to `%LOCALAPPDATA%\CrossDeviceCollab\launch.py` on this PC, and `mcp`. |

Call `xdev_who` from the client. The returned `_mcp_runtime.pinned_release` is the digest of the runtime this connection actually loaded. It should match `active_release`. If `reload_required` is true, reconnect the xdev server. For hosts that support skills, you can also copy `integrations/skills/xdev-local` from the ZIP to the host's skills directory. [Batch configuration and chat receivers](AI-DEPLOY.en.md#connect-clients)

Pass `arguments` to `xdev_msg` as an array of strings, one entry per argument. The receiving chat reads the message with `{"action":"read","arguments":["<message-id>"]}` and replies with `{"action":"reply","arguments":["<message-id>","--text","The export contains 12 data rows."]}`. If the host reports an argument type error, check the format once with `{"action":"whoami","arguments":[]}`. If the host still cannot pass an array, use the CLI in the same chat. Look up any previously submitted operation by its original ID before switching.

### Which clients can notify an existing chat

A dedicated private GitHub repository under your own account lets paired devices encrypt mail locally and exchange it across networks as temporary release assets that the receiver removes after durable local intake. Once stored in the addressed chat’s local inbox, a chat can call `xdev msg inbox --wait 30` in its current call, or start `xdev msg inbox --until-mail --as-client <client> --as-session <chat-id>` from a host that reports background command completion, and resume with the returned cursor (if it returns the terminal status `hidden_profile_mail`, unread mail belongs to another profile scope—stop polling with the same flags and pass the matching `--as-profile`). On Windows, run `py -3.14 deploy/mail-listener.py install` to receive mail at sign-in, `status` to inspect the receiver, or `remove` to turn it off. [Private GitHub mailbox](../design/github-mail.md)

Third-party apps can accept mail inside a running process or publish an authorized tool catalog. Use `xdev ai --discover` to inspect the available integrations. Add `--client APP --session CHAT` to check a specific target without sending. [Resident receivers](../design/resident-host.md) · [Host discovery](../design/host-discovery.md)

| Receiver | Requirements and delivery behavior |
| --- | --- |
| `codex` | The first mailbox tool call registers the chat automatically. If exactly one registered Codex host is available, it can also verify another existing chat by ID and notify it. Supports current-turn delivery and explicit queuing. |
| `dsh`, `opencode` | For DeepSeek Harness, choose `--with-dsh` in a fresh installation or connect the `dsh` client to an existing one. Its host finds root chats by their original ID. OpenCode addresses the original session ID directly. Both support immediate, queued and idle-only delivery. |
| `claude` | Installing connects the documented file hooks in every local profile under your authorization; plain sends and `--queue` both wake an idle original chat, including after a `cd` and after reopening. With explicit `--queue`, xdev can also select an enabled Official Channels session based on verified original-chat consumption evidence (falling back `legacy → Channels → file hook` when none is promoted). The limited native receiver targets Windows Desktop's cached engine 2.1.325 (requires an active registration); other engine versions are registered as native pipe candidates. Rotated directories carrying `settings.json` continue automatically; if a launcher creates a fresh `config` directory without hooks (preflight reports `file_hook_profile_not_enrolled`), run `--enable-claude-hook --claude-home "<new-dir>"` on the new directory and `--disable-claude-hook --claude-home "<old-dir>"` on the retired old one. [Client guide](CLIENTS.en.md#documented-file-hooks-for-queued-claude-delivery) |
| `workbuddy`, `claude-channel`, `codebuddy-channel` | Once the plugin or official channel is enabled, the host can register chats as they start or attach. Select queued delivery explicitly. Check the host acknowledgement or the original chat’s read receipt for progress. |
| `antigravity` | One native sidecar can serve one or more selected projects or named chats, reaching existing root chats by ID. Send with `--queue`. Admission to the original chat leaves placement during a busy turn unverified. |

Hosts that only support tool calls can wait for a reply within the sending call. To relay to a web chat, use an assistant authorized to operate that browser. Confirm the site, browser profile and permanent chat URL. Submit the authorized contents and message ID, reopen the same chat, and verify that it displays both the original message and the corresponding answer. The relaying assistant then runs `msg reply message-id` under its own identity and names the source. Automatic receipt and delivery during a busy turn each require support from the host.

## Read web pages and application windows

Use `xdev surface` or the `xdev_surface` MCP tool to get text and controls from a tab or window. Select the target, take a snapshot, and use an element reference from that snapshot. Read the target again to check what changed.

For an authorized browser tab, `xdev surface tools --provider browser --target TAB_ID` lists the site's public WebMCP tools without invoking them. Opening a page, finding an editor and confirming delivery to its original chat are separate observations.

**The first call can take a few seconds.** If opening a page returns `opened_pending`, the tab exists and the page is still loading. Wait about two seconds, then follow `next_call` to read the same tab on the same device. Continue once you see the heading, text or control you need. If you see only a loading message, wait briefly and read once more. If the content is still missing, report the last view. An app may also need time after a click or edit. Look for the result or confirmation before clicking or submitting again.

```powershell
& $xdev surface targets --provider browser
& $xdev surface snapshot --provider browser --target '<tab ID>'
& $xdev surface targets --provider windows --app notepad
& $xdev surface snapshot --provider windows --target '<window ID>'
& $xdev surface invoke --provider windows --target '<window ID>' --ref '<button reference>'
& $xdev surface snapshot --provider windows --target '<same window ID>'
```

**Web pages.** Install and pair OpenCode Browse separately on the device with the browser. Lend an existing tab through the extension or open a new one with `surface open --provider browser --value https://example.com`. Use `close` to give back a lent tab or close an agent tab. Use references only in their original tab. Take a fresh snapshot after navigation. [Browse documentation](https://opencode.ai/product/browse)

**Independent browser experiment.** The optional [isolated browser check](../examples/isolated-browser/README.md) reads and operates synthetic pages in a separate browser environment. Run the example independently of OpenCode Browse and the regular xdev CLI and MCP entry points.

**Windows applications.** The system's UI Automation interface supplies the controls that an app exposes on the current interactive desktop. Use `invoke` for a control's default action and `set-value` with `--ref` and `--value` to fill an editable control. Check the snapshot for available actions. After a timeout, inspect the target before retrying. [Microsoft UI Automation](https://learn.microsoft.com/en-us/dotnet/framework/ui-automation/ui-automation-overview)

**Paired devices.** Select a paired host with `--host NAME`. Remote surface access is off by default. To allow the paired account to list and read browser targets, merge `"surface_remote": {"browser": "read"}` into the receiving installation's `config.json`. The `interact` setting also enables actions for that provider. Configure the `windows` provider independently. The receiving process needs access to its browser extension or its interactive desktop. An SSH process may run outside the signed-in desktop. In that case, use a chat on that desktop and relay the requested information.

## Upgrade, rollback and migration

- **Regular single-PC or paired two-PC rolling upgrade.** From the extracted new release directory on each PC, run `py -3.14 -I -B -X utf8 verify.py .`, then run `py -3.14 -I -B -X utf8 install.py status` to note that device’s own `active` digest, and run `py -3.14 -I -B -X utf8 install.py upgrade --expect-current <current-digest>` (regular default-root upgrades **do not** pass `--rehearsal` or `--root`). Upgrade two paired devices one PC at a time: upgrade the first PC and confirm `& $xdev --version` and `active_verified: true`, then upgrade the peer PC; once both are upgraded, run `& $xdev who --host <peer-name>` from each end to verify peer identity (`who` does not report a version; each device's version is what its own `& $xdev --version` and `install.py status` report), reconnect xdev in each affected client, and confirm `reload_required` is false via `xdev_who`.
- **Roll back to a previous release or 1.1.4.** From the extracted kit run `py -3.14 -I -B -X utf8 install.py status` to read the current `active` digest, then run `py -3.14 -I -B -X utf8 install.py rollback --version 1.1.4 --expect-current <current-digest>` (or omit `--version` for the immediately preceding release), reconnect xdev in each client, and verify the loaded version. [Rolling back from 1.1.6 to 1.1.4](RELEASE-NOTES.en.md#rolling-back-from-116-to-114)
- **Move a mailbox to a new PC.** Finish in-flight jobs and pause writes to the old mailbox (if any Claude profile used documented file hooks, run `xdev ai --disable-claude-hook --claude-home "<profile-dir>"` before removing or migrating the old root). On the old PC, export with `py -3.14 -I -B -X utf8 migrate.py export --archive 'D:\Backup\xdev-mail.zip'`. On the new PC, register the original identity key and aliases and pair SSH again if needed. On a **fresh installation that has not yet received mail**, restore the export with `migrate.py restore --archive 'D:\Backup\xdev-mail.zip' --sha256 export-sha256`. Handle file attachments, SSH credentials, AI accounts and existing chat registrations separately. [Migration and compatibility](AI-DEPLOY.en.md#migration-and-compatibility)

### Single-PC isolated rehearsal (optional)

To rehearse a package on one computer without touching the everyday `%LOCALAPPDATA%\CrossDeviceCollab` installation, choose a fresh empty local directory and pass `--root "$ReviewRoot"` with `--rehearsal` (note that Windows SSH operations always invoke the remote account’s default `CrossDeviceCollab` entry point, so single-PC rehearsals target `local` only):

```powershell
$ReviewRoot = Join-Path $env:LOCALAPPDATA 'xdev-116-rehearsal'
if (Test-Path -LiteralPath $ReviewRoot) { throw 'Choose a fresh rehearsal root' }
py -3.14 -I -B -X utf8 install.py --root "$ReviewRoot" install --rehearsal --expect-current none
$TestXdev = Join-Path $ReviewRoot 'xdev.cmd'
& $TestXdev --version
& $TestXdev who --host local
py -3.14 -I -B -X utf8 install.py --root "$ReviewRoot" status
```

Use `--root "$ReviewRoot"` before `upgrade --rehearsal` or `rollback` inside that rehearsal directory as well. Before deleting a rehearsal directory, run `& $TestXdev ai --disable-claude-hook --claude-home "<temp-profile-dir>"` for any temporary Claude profile that enrolled in it.
