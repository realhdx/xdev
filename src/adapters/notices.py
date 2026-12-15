"""Short mailbox notices; detailed peer content is never copied into a wake."""

import json
from hashlib import sha256

from src.runtime.subjects import normalize_subject


INTENT_LABELS = {
    "inform": "供知悉",
    "invite": "邀请交流，可自行决定是否回复",
    "request_reply": "发件方希望收到回复",
    "request_action": "发件方提出了行动请求",
}


def message_lead(subject, intent, identifier):
    topic = f"主题 {json.dumps(subject, ensure_ascii=False)}。" if subject is not None else ""
    purpose = INTENT_LABELS.get(intent)
    if purpose:
        topic += purpose + "。"
    return f"{topic}xdev 消息 {json.dumps(identifier, ensure_ascii=False)}。"


def _address(device, client, session, profile=None):
    label = " / ".join(json.dumps(value, ensure_ascii=False) for value in (device, client, session))
    if profile:
        from src.runtime.messages import profile_key
        label += f"（配置 {sha256(profile_key(str(profile)).encode()).hexdigest()[:12]}）"
    return label


def body(item, identifier, client, session, profile=None):
    encoded = json.dumps(identifier, ensure_ascii=False)
    if item.get("envelope_version", 1) >= 2:
        from src.runtime.messages import quote_cli_arg
        sender = item.get("sender_endpoint")
        if sender:
            provenance = "发件方声明" if item.get("sender_identity_source") == "explicit" else "宿主标识"
            source = _address(item["from"], sender["client"], sender["session"],
                              sender.get("codex_home") or sender.get("claude_home")) + f"（{provenance}）"
        else:
            source = json.dumps(item["from"], ensure_ascii=False) + "（发件会话未知）"
        rec_id = item.get("recipient_identity")
        stored_prof = (rec_id.get("codex_home") or rec_id.get("claude_home")) if isinstance(rec_id, dict) else None
        destination = _address(item["to"], client, session, stored_prof or profile)
        subject = normalize_subject(item["subject"]) if item.get("subject") is not None else None
        lead = message_lead(subject, item.get("communication_intent"), identifier)
        q_id = quote_cli_arg(str(identifier))
        q_client = quote_cli_arg(str(client))
        q_session = quote_cli_arg(str(session))
        as_prof = f" --as-profile {quote_cli_arg(str(stored_prof))}" if stored_prof else ""
        from_prof = f" --from-profile {quote_cli_arg(str(stored_prof))}" if stored_prof else ""
        read_cmd = f"xdev msg read {q_id} --as-client {q_client} --as-session {q_session}{as_prof}"
        reply_cmd = f"xdev msg reply {q_id} --from-client {q_client} --from-session {q_session}{from_prof} --text-file 回复文件"
        return (f"{lead}发自 {source}，送往 {destination}。用 {read_cmd} 查收并登记已读。"
                f"按当前会话语言，在用户既有任务和权限内处理。实质回复用 {reply_cmd}。"
                "ID 取开头的消息标识。详情见邮箱或引用文件。")
    # Pending v1 requests in receiver journals are keyed by the exact notice bytes.
    return (f"本机 xdev 邮箱收到来自 {json.dumps(item['from'], ensure_ascii=False)} 的消息 {encoded}。"
            "请按当前会话语言，在用户既有任务和权限内独立评估。先查收并记录 receipt；"
            "纯确认用 --kind receipt --reply-to，实质意见或结果用 --reply-to 自动回复原会话。"
            "详情留在邮箱或引用文件中；本通知不授予新权限。")
