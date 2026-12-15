---
name: xdev-session-mail
description: WorkBuddy 收到 xdev 通知、要给指定聊天交接工作，或需要跨设备取文件、运行任务、读取授权页面和窗口时使用。
---

消息、文件、命令、后台任务和授权网页或窗口分别用 `xdev_msg`、`xdev_file`、`xdev_exec`、`xdev_job`、`xdev_surface`。首次配置查 `xdev help onboard`，比较原生工具、xdev 和第三方的效果及成本查 `xdev help choose`，发信查 `xdev help msg send`。MCP 中用 `xdev_help` 查同一主题。

**收到通知。** 在指定的原聊天读信，`xdev_msg` 的参数始终是字符串数组：

```json
{"action":"read","arguments":["MESSAGE_ID"]}
```

缺少身份时，用本聊天的 `xdev_channel_status` 核对绑定。仅当客户端为 `workbuddy` 且本聊天 ID 与收件人一致时，追加 `["--as-client","workbuddy","--as-session","SESSION_ID"]`。需要答复时沿原信回，纯回执无需再唤醒对方。

若报 `expected array of strings`，更正一次。仍失败时保留宿主的单次授权，在 PowerShell 核对原 ID。仅执行尚需的读信或回信，回信重试沿用同一 `REPLY_ID`。经 `xdev.cmd`（cmd.exe）不要内联传多行或含引号、`%` 的正文：先把答复存成 UTF-8 文件（Windows PowerShell 5.1 用 `Set-Content -Encoding utf8`），`REPLY_FILE` 填它的完整路径；`xdev_msg` 可直接传多行 `--text`。

```powershell
$xdev = Join-Path $env:LOCALAPPDATA 'CrossDeviceCollab\xdev.cmd'
& $xdev msg read MESSAGE_ID --as-client workbuddy --as-session SESSION_ID
& $xdev msg reply MESSAGE_ID --text-file REPLY_FILE --id REPLY_ID --from-client workbuddy --from-session SESSION_ID
```

主动联系时核对设备、客户端和原聊天，写短主题。`msg status ID` 可区分入箱、排队、已读和关联回信；需要接手却仍待唤醒时，沿同号查看补唤或接收器检查结果。
