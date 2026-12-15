import hashlib
import json
from pathlib import Path
import shlex
import tempfile
import unittest
from unittest.mock import patch

from src.adapters import antigravity, notices


CHAT = "c8a2e7f3-66ad-430a-a21d-387ba4d02dda"
SUBJECT = '核对 "草稿"。'
WB_SESSION = "12345678-1234-4234-8234-123456789abc"
# src/adapters/workbuddy.py does not submit a notice over 2,400 UTF-16 bytes (1,200 code units).
WB_LIMIT_UNITS = 1200
V1_NOTICE = ('本机 xdev 邮箱收到来自 "station" 的消息 "v1-id"。请按当前会话语言，在用户既有任务和权限内独立评估。'
             '先查收并记录 receipt；纯确认用 --kind receipt --reply-to，实质意见或结果用 --reply-to 自动回复原会话。'
             '详情留在邮箱或引用文件中；本通知不授予新权限。')


def notification(identifier, intent=None, subject=SUBJECT, version=2):
    marker = "wake-xdev-" + hashlib.sha256(f"{CHAT}\n{identifier}".encode()).hexdigest()[:24]
    item = {"from": "sender", "to": "receiver", "subject": subject, "envelope_version": version,
            "communication_intent": intent}
    header = f'[xdev external AI notice {marker}, from device "sender"] '
    payload = {"op": "notify", "session": CHAT, "message_id": identifier, "notice_id": marker,
               "notice": header + notices.body(item, identifier, "antigravity", CHAT)}
    if version >= 2 and subject is not None:
        payload["subject"] = subject
    return payload


class AntigravityNoticeTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.native = self.enterContext(patch.object(antigravity, "_native", return_value={"response": {}}))
        self.enterContext(patch.object(antigravity, "_trace_notice", return_value={"kind": "native_original_session_notice"}))

    def handle(self, payload):
        return antigravity._handle(self.directory, self.directory / "language_server.exe", [CHAT], payload)

    def test_each_wire_intent_and_legacy_notices_admit_once(self):
        for index, (intent, subject, version) in enumerate([
                ("inform", SUBJECT, 2), ("invite", SUBJECT, 2), ("request_reply", SUBJECT, 2),
                ("request_action", SUBJECT, 2), (None, SUBJECT, 2), (None, None, 2), (None, None, 1)]):
            with self.subTest(intent=intent, subject=subject, version=version):
                payload = notification(f"message-{index}", intent, subject, version)
                self.assertEqual(self.handle(payload)["status"], "admitted")
                self.assertEqual(self.handle(payload)["status"], "already_admitted")
                sends = [c for c in self.native.call_args_list if c.args[1] == "send-message"]
                self.assertEqual(len(sends), index + 1)
                self.assertEqual(sends[-1].args[2:], ("--title=" + (subject or "Xdev external AI notice"),
                                                       CHAT, payload["notice"]))

    def test_subject_id_and_intent_must_match_before_any_native_call(self):
        original = notification("letter-1", "request_reply")
        variants = [{**original, "subject": "别的主题"}]
        for old, new in [('消息 "letter-1"', '消息 "letter-10"'), ("发件方希望收到回复。", "任意文字。"),
                         ('消息 "letter-1"。', '消息 "letter-1"附注。')]:
            self.assertIn(old, original["notice"])
            variants.append({**original, "notice": original["notice"].replace(old, new)})
        for payload in variants:
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                self.handle(payload)
        self.native.assert_not_called()
        self.assertFalse((self.directory / "admissions.sqlite3").exists())


def workbuddy_notice(identifier, item):
    """The notice text as src/adapters/workbuddy.py builds it before its literal-ID and length checks."""
    marker = "wake-xdev-" + hashlib.sha256(f"{WB_SESSION}\n{identifier}".encode()).hexdigest()[:24]
    return (f"[xdev notice {marker}, from {json.dumps(item['from'], ensure_ascii=False)}] "
            + notices.body(item, identifier, "workbuddy", WB_SESSION))


def utf16_units(text):
    return len(text.encode("utf-16-le")) // 2


def v2_letter(*, client="claude", session="00000000-0000-4000-8000-000000000001", subject="核对导出行数",
              intent="request_reply", source="host", sender_profile=None, frm="laptop", to="desktop"):
    sender = {"device": frm, "client": client, "session": session, **({"codex_home": sender_profile} if sender_profile else {})}
    return {"envelope_version": 2, "from": frm, "to": to, "subject": subject, "communication_intent": intent,
            "sender_identity_source": source, "sender_endpoint": sender,
            "recipient_identity": {"device": to, "client": "workbuddy", "session": WB_SESSION}}


class NoticeReplyCommandTests(unittest.TestCase):
    """R1 (inc review_round1): v2 notices suggest --text-file for a reply; v1 notices keep their exact bytes."""

    def reply_command(self, text):
        return text.split("实质回复用 ", 1)[1].split("。", 1)[0]

    def test_v2_reply_command_names_a_reply_file_and_parses_as_a_local_command(self):
        from src.cli import main
        identifier = "reply-" + "0" * 64
        text = notices.body(v2_letter(), identifier, "workbuddy", WB_SESSION)
        command = self.reply_command(text)
        self.assertEqual(command, f"xdev msg reply {identifier} --from-client workbuddy --from-session {WB_SESSION} "
                                  "--text-file 回复文件")
        self.assertNotIn("--text 回复内容", text)
        parsed = main._parser().parse_args(shlex.split(command, posix=False)[1:])
        self.assertEqual((parsed.message_id, str(parsed.text_file), parsed.text), (identifier, "回复文件", None))
        profiled = {**v2_letter(), "recipient_identity": {"device": "desktop", "client": "codex", "session": CHAT,
                                                          "codex_home": r"C:\p\.codex"}}
        self.assertTrue(self.reply_command(notices.body(profiled, "cx-1", "codex", CHAT)).endswith(
            r"--from-profile C:\p\.codex --text-file 回复文件"))

    def test_v1_notice_bytes_are_unchanged(self):
        for item in ({"envelope_version": 1, "from": "station"}, {"from": "station"}):
            with self.subTest(item=item):
                self.assertEqual(notices.body(item, "v1-id", "claude", CHAT), V1_NOTICE)

    def test_workbuddy_length_still_admits_typical_and_longest_accepted_fields(self):
        """Guard (holds before and after R1): cases WorkBuddy accepted before R1 still fit its 1,200-unit limit."""
        id_max = "r+" + "x" * 126      # 128 characters; '+' makes quote_cli_arg add quotes
        cases = {
            "typical": ("reply-" + "0" * 64, v2_letter()),
            "max_cjk_subject48_opencode104": (id_max, v2_letter(client="opencode", session="ses_" + "Z" * 100,
                                                                 subject="核" * 48, intent="invite", source="explicit",
                                                                 frm="a" * 63, to="b" * 63)),
            "max_ascii_subject96_codex_profile": (id_max, v2_letter(client="codex", subject="S" * 96, intent="invite",
                                                                     source="explicit", sender_profile="C:\\p\\.codex",
                                                                     frm="a" * 63, to="b" * 63)),
            "max_ascii_subject96_codebuddy_channel": (id_max, v2_letter(client="codebuddy-channel", subject="S" * 96,
                                                                         intent="invite", source="explicit",
                                                                         frm="a" * 63, to="b" * 63)),
        }
        for name, (identifier, item) in cases.items():
            with self.subTest(case=name):
                notice = workbuddy_notice(identifier, item)
                self.assertIn(identifier, notice)
                self.assertLessEqual(len(identifier.encode("utf-16-le")), 512)
                self.assertLessEqual(utf16_units(notice), WB_LIMIT_UNITS, utf16_units(notice))
