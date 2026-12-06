import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.adapters import antigravity, notices


CHAT = "c8a2e7f3-66ad-430a-a21d-387ba4d02dda"
SUBJECT = '核对 "草稿"。'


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
