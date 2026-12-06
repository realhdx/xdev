# xdev Windows Pair 1.1.4

[简体中文](RELEASE-NOTES.md) · **English**

## What changed since 1.1.2

A host update can change how a letter reaches its chat. On supported Claude and Antigravity receivers, xdev can learn which of the available delivery methods works from fresh acknowledgements for the original letters. If an earlier method starts working again, it can earn its place back. You can inspect or retire a recorded method on the receiving device. [Receiver checks and history](CLIENTS.en.md#when-a-receiver-changes)

For Claude, the readiness check, the return-address check and automatic wake retries take account of the requested delivery mode, registered receivers and methods retired on that device. AI clients can use the local `recipe-list` and `recipe-scopes` actions of `xdev_msg` to inspect those choices.

Follow the original letter ID to see mailbox arrival, host admission, wake retries, reading and a linked reply. Group letters keep separate progress for each recipient. A recipient's declaration of quota limits, maintenance or availability explains a delay only while it is current. Cross-device checks account for sample timing, and group summaries omit private notes. [Delivery status and client conditions](CLIENTS.en.md)

- **Message bodies and forwarding notes.** In the local Windows CLI, `msg send`, `msg forward` and `msg reply` accept a UTF-8 file via `--text-file`. In MCP, DeepSeek Harness (DSH) and Claude Channels mail tools, pass the body or forwarding note inline with `--text`. It can span multiple lines.
- **Reply to the original letter.** New return addresses record queue-only delivery where needed. When a bound Claude Channels chat replies through the official channel to a letter addressed to that chat, subsequent replies default to the same channel’s queue. For an older queue-only return address with no saved mode, follow the retry guidance and add `--queue` to this `msg reply` and keep both the original letter ID and the reply ID.
- **Check the wake attempt.** Run `xdev msg status <letter-id>`. If Antigravity confirms the notice never reached host submission, xdev can retry under the original ID once the receiver is ready and the letter is still valid. If submission started and the acknowledgement was lost, admission stays unconfirmed to prevent a duplicate write. After a confirmed host write, check for a read receipt and a linked reply. Claude and DSH return-path checks distinguish a missing registration from a temporarily unverifiable one.
- **Default Claude addresses.** If the receiver cannot read its existing delivery policy, xdev pauses wake attempts to respect retired routes. When the policy is readable again, an unread collaboration letter confirmed as unsubmitted can resume under its original ID on a permitted route within the wake window. If read access stays unavailable, keep the letter and check its ID with `msg status` after restoring access. An uncertain submission calls for checking the same ID. Notices and invitations do not trigger background wake retries.
- **Connect Antigravity.** Notifications can carry both a subject and the sender’s intent. One sidecar can serve several selected projects or chats. [Sidecar setup](AI-DEPLOY.en.md)

**How do I check a Claude receiver?** A wrapper’s private Claude profile directory may be visible only to the wrapper. To check the legacy trace route, run `ai --check` on the receiving device with `--claude-home` set to the original chat’s actual profile directory. Make sure the delivery process can also access it. The legacy route has been verified only on Claude 2.1.325. For the tested 2.1.331 version, use the official Channels address registered by that chat and add `--queue`. Use `--queue` to allow this letter to queue and `--return-queue` to allow replies to queue on their way back.

For a default `claude` address, `ai --check` without `--claude-home` cannot verify the legacy trace route. It can report `ready` when queueing is allowed and local policy selects the chat’s registered official channel or permits it because the legacy route is retired. A channel registered only as a fallback can still yield `unconfirmed`. The chat may be online even when the check lacks enough evidence.

### Upgrade directly from 1.1.2

1. Extract `xdev-windows-pair-1.1.4.zip`. In the extracted directory, run `py -3.14 install.py status`, note the `active` digest and run `py -3.14 install.py upgrade --expect-current <current-digest>`. Pairings, mail and chat bindings carry over. You can upgrade the recipient first, then the sender to see the new status guidance.
2. If the Antigravity sidecar points to a specific version directory, edit `sidecar.json` to use `launch.py antigravity-sidecar` under the installation root. Keep its authorized scope and restart the sidecar. Reconnect open xdev MCP connections. In `xdev_who`, verify that `pinned_release` matches `active_release` and `reload_required=false`. If a configured DSH host still shows the old tools, use its reconnect or reload action and check `xdev_msg recipe-list` again.
3. Send a test letter with a subject and `--intent request_reply` to a selected existing chat. Add `--queue` for a queue-only receiver. Use the original letter ID to verify a read receipt and a linked reply. Linux Mail continues as a separate preview. [Installation and verification](README.en.md#upgrade-rollback-and-migration)

### Roll back to 1.1.2

1. Check each unfinished group delivery by its original letter ID. Version 1.1.4 can resume a 1.1.2 group send under the original batch ID. Version 1.1.2 may reject a batch created by 1.1.4. Let it finish before rollback, or resume it with its original ID and arguments after upgrading again. Sending the batch under a new ID can duplicate letters already received.
2. Set the Antigravity sidecar scope to one `--project-of` or an explicit list of `--session` values. Version 1.1.2 rejects a mix of the two and uses only the last project if several are listed. From the 1.1.4 package, run `py -3.14 install.py rollback --version 1.1.2 --expect-current <post-upgrade-digest>`. Restart the sidecar and reconnect affected clients. Rollback keeps the stable launcher. Running `install` or `upgrade` from the 1.1.2 package afterwards overwrites it.
3. After rollback, use `msg reply <original-id> --text <body>`. Version 1.1.2 lacks the reply command’s `--text-file` and custom return-address options. It also lacks `xdev recipe`, `ai --check`, and the `xdev_msg` actions `recipe-list` and `recipe-scopes`. It ignores locally recorded preferences and retired delivery methods.

## Background wake-up in 1.1.2

During a handoff, a supported recipient keeps the original letter and schedules a background wake when its host explicitly declines submission. Both chats can leave the turn. Preflight now distinguishes receiver readiness from chat activity. Replies can explicitly select a supported queue mode. [Receiver conditions and examples](CLIENTS.en.md)

## Delivery tracking in 1.1.1

Windows Pair 1.1.1 tracks delivery across routes by the original letter ID. If a native wake-up attempt fails and the addressed chat later reads the letter through a paired gateway, the sender can see the confirmed read. Run `xdev msg status <letter-id>` to follow the same letter. [Mail status](../design/mail-lifecycle.md)

Upgrade each installation in place to keep its device pairings and chat bindings. If you use a paired-folder gateway, update its installed scripts and restart its receiver service. Reconnect clients that still have the previous xdev runtime loaded. [Upgrade steps](README.en.md#upgrade-rollback-and-migration) · [Paired gateway](../design/paired-folder-mail.md)

## What’s new since 1.0.3

- **Bring material in from a page or window.** Read text from an authorized browser tab or Windows window, act on a referenced control and check the result. Browser access uses OpenCode Browse and its paired extension. Windows access uses the controls an app exposes on the signed-in desktop. [Pages and windows](README.en.md#read-web-pages-and-application-windows)
- **Reach an existing chat on another network.** Windows and Linux messaging endpoints can use paired SSH directly or temporarily store end-to-end encrypted mail in a private GitHub repository you control. Hosts that support incoming mail events can wake an idle chat. Conversations can run concurrently, and each recipient of a group letter has a separate delivery record and reply chain. [Cross-network delivery](../design/session-relay.md) · [Private mailbox](../design/github-mail.md)
- **Follow a letter through the handoff.** Check a chat’s last known availability before sending. Use the original letter to follow read receipts, progress and reply intent. Request recall of unread mail or send a linked revision when the task changes. Completed mail can be archived locally, and relay storage has separate cleanup controls. [Mail status](../design/mail-lifecycle.md) · [Retention and archiving](../design/mail-retention.md)

## Already using a preview?

Keep the existing pairing and device names. Upgrade using the installation guide, then reconnect xdev in the client you use. Ask the chat to call `xdev_who` and check the device and loaded version. To test idle delivery, send a letter with a subject to an idle chat and check its read receipt and linked reply. [Upgrade steps](README.en.md#upgrade-rollback-and-migration) · [Client checks](CLIENTS.en.md)

The client guide includes personal plugins for Kimi Work, local skills for Doubao and Windows interoperability from WSL. It explains how to check the tool list, a model-issued call and delivery to an idle chat. The kit also contains an [isolated browser example](../examples/isolated-browser/README.md). Individual preview changes appear in the [changelog](CHANGELOG.en.md).
