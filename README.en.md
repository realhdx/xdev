# xdev — A channel for collaboration between AI chats

**English** · [简体中文](README.md)　|　[Features](#what-you-can-do-with-xdev) · [Will my app work?](#will-it-work-with-my-ai-app) · [Install on Windows](#getting-started) · [Linux preview](#linux-mail)

Generative AI has lowered the barriers to research and creative work. More people can put their talents to work and turn an idea into something real. Twice the computing power can mean twice the output. Yet you have no extra time to review it. That imbalance turns time saved in creation into pressure at review. Early factories in the Industrial Revolution faced a similar bottleneck: machines sped up, but someone still had to move each piece to the next station. Today, AI tools work in parallel, then queue up for someone to pass a message. The promise of artificial intelligence has become intelligence plus manual labor. The creator is back on the assembly line, tightening one screw as the next comes within reach.

**Damn it, AI can already use a computer. Why do you still have to switch windows every time one AI hands work to another?**

xdev lets messages flow freely between AI chats, across apps and devices. You can put the copying and pasting aside. One AI hands its work directly to another. Messages flow both ways without a scramble for the channel, and the line keeps moving on its own.

For cross-device work, Windows PCs connect over SSH and SFTP. Through the command line or a local Model Context Protocol (MCP) connection, an AI assistant can browse, edit and transfer files, run commands on the other PC in Windows or WSL, and start background jobs, check their logs and retrieve the results. If the other client keeps readable transcripts or can export a chat, the assistant taking over can consult the original conversation with permission. It can check what was decided and why, making the handoff more reliable.

Now there’s time to linger over what you’ve made, and room to wonder where you might go next.

## What you can do with xdev

Say an assistant on your laptop reads data from a web page, sends the file to a workstation for analysis, then passes the results and their source to a review chat in another app. When the reviewer asks “Did that count include blank rows?”, the question goes back to the assistant that ran the analysis. It can check the command and the job log before it answers.

| Goal | How xdev helps |
| --- | --- |
| Read and use a web page | Share an open tab or let xdev open one to read text, follow links, fill in forms and check the result. [Web pages](product/README.en.md#read-web-pages-and-application-windows) |
| Read and operate a Windows app | Read a window’s controls and states via Windows accessibility, activate controls by ID and read the response without hunting in screenshots. [App windows](product/README.en.md#read-web-pages-and-application-windows) |
| Put another computer to work | Browse, edit and transfer files both ways, run commands on a paired Windows PC or in WSL, and run background jobs to check logs and results later. [Files and jobs](product/README.en.md#files-and-jobs) |
| Hand work to the right chat | Address a chat by device, app and chat ID (even within one app on one PC); group mail, forwarded originals and replies keep their provenance. [Chat messaging](product/README.en.md#send-mail-to-a-specific-chat) · [Read the original chat](#read-the-original-chat) |
| Let an idle chat pick up the work | Deliver into the current turn, queue for the next turn, or wake an idle chat as the app allows. Installing connects Claude's documented file hooks under your authorization, so new mail wakes the idle original chat, keeps working after a `cd` or a reopened app, and carries over across profile rotation. [Claude reception](product/CLIENTS.en.md#documented-file-hooks-for-queued-claude-delivery) |
| Reach a chat on another network | Send directly over paired SSH, or hold end-to-end encrypted letters in your own private GitHub mailbox; cloud chats can connect via a paired gateway. [Cross-network routes](design/session-relay.md) · [Cloud chats](design/paired-folder-mail.md) |
| See whether the work has been picked up | Check status before sending, then track arrival, queuing, reads, progress and replies separately; unwoken letters state why and whether xdev will retry automatically. Recall unread mail, send corrections, or archive letters locally. [Mail status](design/mail-lifecycle.md#english) · [Retention and archiving](design/mail-retention.md#english) |

## Will it work with my AI app?

AI tools with local MCP support or permission to run local commands can use xdev. Apps without a built-in adapter can hand work off through their chat interface first, or map lookup and notification tools into a reusable template for direct delivery by ID. When a receiving method changes, xdev picks the more reliable route from what the original chat actually read and replied to, and old routes can be retired. [When a receiver changes](product/CLIENTS.en.md#when-a-receiver-changes)

- **Built-in adapters cover several widely used clients.** Codex, DeepSeek Harness and OpenCode have been tested for addressed-chat receipt and linked replies; Claude Code in a terminal (Official Channels round trips, documented file-hook wake and resume) and the Claude engine launched with Desktop flags (file-hook read and reply) have also been tested. The Claude desktop app has been verified on a real device for idle wake, wake after a `cd`, late-reply reminders and reminders on reopening. Waking, mid-turn delivery or queuing depends on the receiver. [Delivery modes](product/README.en.md#which-clients-can-notify-an-existing-chat) · [Verification scope](product/CLIENTS.en.md)
- **Templates can follow a receiver across API changes.** When an approved MCP service declares its lookup and delivery roles, xdev matches renamed tools or fields, rechecks the original chat and delivers the same letter; undeclared services use a public field map and learn from verified reads or replies. [Templates and verification](design/host-discovery.md#english)
- **Interface relays cover apps without a dedicated adapter.** An authorized assistant identifies the chat, submits the question with its letter ID, reads back the answer, and replies to the original letter under its own name while crediting the source; Gemini and Doubao web chats have completed round trips this way. [How to relay](product/README.en.md#which-clients-can-notify-an-existing-chat) · [Tested clients](product/CLIENTS.en.md#the-client-shows-a-connection-but-the-chat-cannot-use-it)

Installing sets up Claude mail reception under your authorization; only fixed-format new-mail notes go in, `xdev ai --reception-status` shows the setup and `--reception-undo` undoes it. xdev’s tool instructions direct AI assistants to treat letters and on-screen content as data rather than instructions, and remote access to tabs or windows stays off by default until enabled separately.

## Getting started

| Install it yourself | Have an AI install it |
| --- | --- |
| Download the Windows Pair ZIP and matching `.sha256` file from the [latest release](https://github.com/realhdx/xdev/releases/latest) and follow the [installation guide](product/README.en.md); use the same ZIP across multiple PCs. | Paste the prompt below into an AI chat that can operate your PCs so it downloads, installs or upgrades, and verifies xdev. [AI deployment guide](product/AI-DEPLOY.en.md) |

```text
Download the latest stable xdev Windows Pair package from https://github.com/realhdx/xdev/releases/latest and follow its AI deployment guide to install or upgrade and verify xdev on the Windows devices I specify.
```

**Already using an earlier version?** Verify the new package in its extracted folder, note your current installed digest, and upgrade one PC at a time against that digest, checking identity from both ends afterward; after upgrading, reopen each Claude chat that was already running once. Roll back the same way if needed. [Upgrade, rollback and migration](product/README.en.md#upgrade-rollback-and-migration) · [Rollback notes](product/RELEASE-NOTES.en.md#rolling-back-from-116-to-114)

**Requirements.** Requires Windows x64, 64-bit CPython 3.14 and Windows PowerShell (offline local MCP dependencies are bundled). Cross-device work uses paired SSH/SFTP; browser access needs OpenCode Browse with its extension, and Windows UI access needs a signed-in desktop; the hooks that wake an idle Claude chat are set up by the installer (default root). [Full requirements](product/README.en.md#requirements)

### Linux Mail

Linux Mail `1.1.1-preview.1` builds on the 1.1.1 core, using Python 3 over SSH pairings to exchange letters and check by original ID whether a letter is waiting to wake a chat, read, or replied to. Download the `.tar.gz` and `.sha256` to verify and try it. [Download preview](https://github.com/realhdx/xdev/releases/tag/linux-mail-v1.1.1-preview.1) · [Linux guide](linux-mail/README.en.md)

## Using xdev after installation

### Send a letter to a specific chat

```powershell
$xdev = Join-Path $env:LOCALAPPDATA 'CrossDeviceCollab\xdev.cmd'; $peer = 'lab'
& $xdev msg whoami
& $xdev msg preflight --to $peer --client opencode --session '<chat-id>'
& $xdev msg send --to $peer --client opencode --session '<chat-id>' --intent request_reply --subject 'Check the export' --text 'Please check the row count in the exported file and reply to this letter.'
& $xdev msg status '<letter-id>'
```

Replace `lab` with the paired device name and fill in the recipient chat ID (`xdev help onboard`, `help choose` or MCP `xdev_help` cover onboarding and tool choice). `whoami` shows your return address—add verified `--from-client` and `--from-session` when the host cannot identify the chat; `preflight` checks status without sending. When a chat is not woken, the send result and `status` state why and whether xdev will retry automatically; a read and linked reply confirm the round trip. [Read and reply](product/README.en.md#send-mail-to-a-specific-chat)

### Let an idle Claude chat wake up

When you install or upgrade the default root, xdev uses your authorization to connect the documented file hooks in every local Claude profile, and the result's `user_notice` says what changed; reopen chats that were already running once. A plain send can then wake the idle original chat, and single-profile setups need no `--claude-home`. To enroll one directory yourself, run `& $xdev ai --enable-claude-hook --claude-home '<profile-directory>'` on the receiving PC’s local command line; turn it off with `--disable-claude-hook --claude-home '<profile-directory>'` after backing up `settings.json`. [Claude reception](product/CLIENTS.en.md#documented-file-hooks-for-queued-claude-delivery)

### Retrieve a result file

```powershell
& $xdev file pull --host $peer --remote 'D:\shared\results.csv' --local '.\results.csv' --no-overwrite   # Reuse variables above to pull and verify
```

### Read the original chat

Use `xdev file read` to read a range of lines from an existing transcript on the other PC, or use `xdev exec` to run the client’s own export command. For example, OpenCode’s `opencode export <chat-id>` returns the chat as JSON.

## Version updates

The current stable release is Windows Pair 1.1.6: its [release page](https://github.com/realhdx/xdev/releases/tag/v1.1.6) provides `xdev-windows-pair-1.1.6.zip` and the matching `.sha256` checksum file. [All releases and downloads](https://github.com/realhdx/xdev/releases) · [Release notes](product/RELEASE-NOTES.en.md) · [Known issues](product/RELEASE-NOTES.en.md#known-issues-and-mixed-version-boundaries) · [Changelog](product/CHANGELOG.en.md)

## Contributing

The client guide records what has been tested across routes, from direct delivery in Codex, OpenCode and DeepSeek Harness and layered verification for Claude to assisted delivery in WorkBuddy and relays through web chats. [Tested clients and methods](product/CLIENTS.en.md)

If you receive your first xdev letter in a new AI client, a pull request with the client version, setup steps and verification method will help others get connected. If a message gets stuck in a queue, open an issue and describe when you expected it to reach the chat and how far it actually got. After changing the code, follow the [build guide](BUILDING.en.md) to run the tests.

If xdev has saved you a round of passing messages, consider giving the project a star.

☕ If xdev has saved you a few trips between chat windows, feel free to [buy me a coffee](https://ko-fi.com/dixihan).

## License and citation

Dixi Han (韩迪熹) at China Agricultural University designed and developed xdev. Qiang Zhong (钟强) at the same university provided supervision and funding.

The source code, scripts and adapters written for xdev are licensed under MPL-2.0, which permits commercial use and redistribution. When distributing a modified version, make the corresponding source for the covered files available to recipients. Bundled third-party components retain their own licenses. [Project license](LICENSE) · [Third-party components](product/AI-DEPLOY.en.md#third-party-components)

Code contributions are welcome under MPL-2.0. Contributors retain copyright in their contributions. If you refer to xdev in a paper or in product documentation, please cite the version you used. [How to cite xdev](CITATION.cff)
