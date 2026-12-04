---
name: xdev-session-mail
description: WorkBuddy 与同机或跨设备的指定 AI 聊天传话、交接、唤醒和查回信时使用。也处理收到的 xdev 通知，按原信编号确认送达、原聊天已读及关联答复。
---

**主动联系对方。** 确定设备、客户端和既有聊天 ID。需要对方接手时，用 `msg preflight --to DEVICE --client APP --session CHAT` 核对地址和状态，再向该地址发一封带短主题的信。若只是告知，可在设备入箱后报告已留言，无需等待对方回信。

**收到通知。** 在通知指定的原聊天查收，保留主题和原信 ID。

**工具参数。** xdev_msg 的 `arguments` 是字符串数组。即使只有一个 ID，也传数组。以下 JSON 中的标记应换成真实值。

```json
{"action":"read","arguments":["MESSAGE_ID"]}
```

若宿主提示需要身份，可用本聊天的 `xdev_channel_status` 查当前绑定。确认客户端为 workbuddy、当前聊天 ID 与通知收件人一致后，使用 `["MESSAGE_ID","--as-client","workbuddy","--as-session","SESSION_ID"]`。不得借用另一聊天身份。只需确认收到时，用原信的已读登记或纯回执。

**避免空转。** 如果宿主报告 `expected array of strings`，按上面的形状更正一次。相同错误再次出现时，使用已安装的本机命令入口。保留宿主原有的单次授权机制。以下为 PowerShell，替换原信 ID、当前聊天 ID、答复正文和本次回信的稳定 ID 后执行。

```powershell
$xdev = Join-Path $env:LOCALAPPDATA 'CrossDeviceCollab\xdev.cmd'
& $xdev msg read MESSAGE_ID --as-client workbuddy --as-session SESSION_ID
& $xdev msg reply MESSAGE_ID --text '答复正文' --id REPLY_ID --from-client workbuddy --from-session SESSION_ID
```

**确认交接。** 新回信沿用原信的返回地址，并有自己的稳定 ID。在发信聊天用 `msg status ID` 查看该次发信或回信的汇总状态。要求接手时，若只见设备入箱或排队，继续查同一编号。若已安排后台补唤，收件设备会继续处理。若没有自动补唤且提示宿主未绑定，先在目标设备用 `ai --discover --client APP --session CHAT` 核对原聊天；有唯一匹配且宿主支持时，按其提示在现有授权内接通，再查原编号。已有原聊天已读或关联回信时，跳过唤醒。超时、目标不明或仍缺少入口时，报告具体待确认项，保留原 ID，避免换入口重发或操作窗口催收。

确需实质答复时，用 `msg wait --reply-to ID --substantive-only --timeout 30` 限时等候，到期交代进度。
