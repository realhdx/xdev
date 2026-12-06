"""A recipe observation may guide a sender. Only a host receipt proves admission."""

import json
from io import BytesIO
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from src.adapters import caller_context, inprocess_cli, recipe_guidance
from src.cli import contact, main
from src.runtime import github_mail, mail_contact, outbox, session_relay, ssh_mail
from src.runtime.subjects import normalize_subject


PUBLIC = {"reason": "host_contract_changed", "can_retry_after_check": True}
NATIVE = {"ok": False, "status": "requires_activation", "submitted": False,
          "recipe_feedback": {**PUBLIC, "drift_diff": {"observed": "private-host-version"},
                              "receiver_cli_args": ["private-host-command"]}}


class RecipeDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("src.runtime.wake_worker.ensure", return_value="running"))
        for node, other in (("alpha", "beta"), ("beta", "alpha")):
            root = self.temp / node
            root.mkdir()
            (root / "state").mkdir()
            config = {"device": node, "peers": {other: {"mail_receivers": [{"client": "editor", "session": "draft"}]}}}
            (root / "config.json").write_text(json.dumps(config), encoding="utf-8")
        self.src, self.dest = self.temp / "alpha", self.temp / "beta"
        self.author = {"device": "alpha", "client": "writer", "session": "review"}
        self.target = {"device": "beta", "client": "editor", "session": "draft"}
        self.letter = {"envelope_version": 2, "id": "receipt-1", "from": "alpha", "to": "beta",
                       "text": "Please review", "sender_endpoint": self.author, "reply_endpoint": self.author,
                       "recipient_identity": self.target, "recipient_endpoint": self.target}
        self.notice = {"id": self.letter["id"], "client": "editor", "session": "draft", "steer": True}

    def test_send_and_status_reconstruct_the_same_check_and_stop_after_exact_read(self):
        sender = "session-00000000-0000-4000-8000-000000000001"
        recipient = "session-00000000-0000-4000-8000-000000000002"
        identifier = self.letter["id"]

        def call(session, *args):
            with caller_context.bind_dsh(session):
                return inprocess_cli.invoke(["msg", *args], root=self.src)

        with (patch("src.adapters.sessions.discover", return_value={"status": "not_available"}),
              patch("src.adapters.sessions.notify", return_value=NATIVE) as notify):
            sent = call(sender, "send", "--to", "alpha", "--client", "dsh", "--session", recipient,
                        "--id", identifier, "--text", "Please check.", "--wait-reply", "0", "--queue")
            status = call(sender, "status", identifier)
            for result in (sent, status):
                self.assertEqual(result["delivery"]["state"], "pending_wake", result)
                guidance = result["follow_up"]["recipe_feedback"]
                self.assertEqual(guidance["reason"], PUBLIC["reason"])
                self.assertEqual(guidance["receiver_cli_args"][-1], identifier)
                self.assertNotIn("private-host", json.dumps(guidance))
            self.assertEqual(status["dispatch"]["submission"]["native_attempt"]["recipe_signal"], PUBLIC)
            self.assertNotIn("private-host", json.dumps(status))
            self.assertTrue(call(recipient, "read", identifier)["ok"])
            read = call(sender, "status", identifier)
            self.assertEqual(read["delivery"]["state"], "read")
            self.assertNotIn("recipe_feedback", read["follow_up"])
            notify.assert_called_once()

    def test_ssh_returns_only_bounded_signal_and_duplicate_notice_cannot_retry(self):
        def accept(service, action, payload):
            return ssh_mail.receive(self.dest, "alpha", {
                "expected_device": "beta", "service": service, "action": action, "payload": payload})

        accept("msg", "deliver", self.letter)
        with patch("src.adapters.sessions.notify", return_value=NATIVE) as notify:
            first = accept("ai", "notify", self.notice)
            repeated = accept("ai", "notify", self.notice)
            notify.assert_called_once()
        for response in (first, repeated):
            self.assertEqual(response["recipe_feedback"], PUBLIC)
            self.assertNotIn("private-host", json.dumps(response))
            self.assertFalse(response["ok"])

    def test_unclassified_attempt_does_not_imply_contract_drift_or_a_retry(self):
        for native in ({"status": "unknown"}, {"status": "binding_unverified", "submitted": False},
                       {"status": "requires_activation", "diagnostic_code": "no_live_registration"},
                       {"status": "queued", "submitted": True}, {"status": "unknown", "submitted": "true"}):
            self.assertIsNone(mail_contact.native_recipe_signal(native))
        actual = {"status": "unknown", "send_attempted": True, "recipe_feedback": {"reason": "private-host-version"}}
        unknown = mail_contact.native_recipe_signal(actual)
        self.assertEqual(unknown, {"reason": "unclassified_receiver", "can_retry_after_check": False})
        self.assertEqual(session_relay.report_signal(session_relay._report_subject(unknown)), unknown)
        reconstructed = recipe_guidance.sender_feedback(unknown, "editor", "draft", self.letter["id"])
        self.assertNotIn("receiver_cli_args", reconstructed)
        self.assertNotIn("private-host", json.dumps(reconstructed))

    def test_standard_windows_peer_rpc_redacts_local_recipe_details_before_serializing(self):
        frame = json.dumps({"service": "ai", "action": "notify", "payload": self.notice}).encode()
        with (patch("sys.stdin", SimpleNamespace(buffer=BytesIO(frame))),
              patch.object(main, "_request", return_value={**NATIVE, "diagnostic_code": "v1"}),
              patch.object(main, "_emit", side_effect=lambda result: result)):
            result = main._serve_one(self.dest)
        self.assertEqual(result["recipe_feedback"], PUBLIC)
        self.assertEqual(result["diagnostic_code"], "v1")
        self.assertNotIn("private-host", json.dumps(result))

    def test_native_relay_attempt_generates_a_correlated_report_but_mailbox_only_does_not(self):
        settings = SimpleNamespace(root=self.dest, local="beta", allows=lambda *args: True)
        with patch("src.adapters.sessions.notify", return_value=NATIVE) as host:
            addressed = session_relay._receive(settings, "alpha", self.letter, self.notice, True)
            report = addressed["_report"]
            self.assertEqual(report["reply_to"], self.letter["id"])
            self.assertEqual(session_relay.report_signal(report["subject"]), PUBLIC)
            self.assertNotIn("private-host", json.dumps(addressed))
            second = {**self.letter, "id": "receipt-2"}
            mailbox = session_relay._receive(settings, "alpha", second, None, True)
            self.assertEqual(mailbox["_report"]["subject"], "xdev delivery report")
            self.assertEqual(json.loads(mailbox["_report"]["text"])["session_status"], "not_requested")
            host.assert_called_once()

    def test_v1_receipt_adds_only_a_frozen_human_subject_and_authenticates_its_observation(self):
        identifier = self.letter["id"]
        outbox.remember(self.src, self.letter, delivery_report=True)
        settings = SimpleNamespace(root=self.dest, local="beta")
        report = session_relay._report(settings, "alpha", self.letter, {"session_notification": NATIVE})
        self.assertEqual(normalize_subject(report["subject"]), report["subject"])
        self.assertEqual(session_relay.report_signal(report["subject"]), PUBLIC)
        self.assertNotIn("private-host", json.dumps(report))
        self.assertTrue(github_mail._receipt_shape(report))
        expected = {"schema": session_relay.REPORT_SCHEMA, "message_id": identifier, "inbox_status": "received",
                    "session_status": "requires_activation", "placement": "unknown"}
        self.assertEqual(json.loads(report["text"]), expected)
        self.assertEqual(report, session_relay._report(settings, "alpha", self.letter,
                         {"session_notification": {"status": "already_read"}}))
        for forged in ({"from": "alpha"}, {"id": "other"}, {"recipient_identity": self.target}):
            self.assertFalse(outbox.record_report(self.src, {**report, **forged}))
        self.assertNotIn("recipe_signal", outbox.status(self.src, identifier, self.author))
        self.assertTrue(outbox.record_report(self.src, report))
        self.assertTrue(outbox.record_report(self.src, {**report, "subject": session_relay.REPORT_SUBJECT}))
        status = outbox.status(self.src, identifier, self.author)
        self.assertEqual(status["report"], expected)
        self.assertEqual(status["recipe_signal"], PUBLIC)
        self.assertFalse(outbox.status(self.src, identifier, self.target)["ok"])
        status.update(delivery={"state": "pending_wake"}, recipient_identity=self.target)
        contact.guide(status, SimpleNamespace())
        self.assertEqual(status["follow_up"]["recipe_feedback"]["reason"], PUBLIC["reason"])
        self.assertNotIn("private-host", json.dumps(status))

    def test_legacy_unknown_or_inapplicable_subjects_keep_only_original_report(self):
        for i, (native, subject) in enumerate((
                (NATIVE, "xdev delivery report"),
                (NATIVE, "xdev delivery report - private-host-command"),
                ({"status": "not_requested"}, session_relay._report_subject(PUBLIC)),
                ({"status": "admitted", "delivery_receipt": {"scope": "original_session"}}, session_relay._report_subject(PUBLIC)))):
            with self.subTest(subject=subject, native=native["status"]):
                letter = {**self.letter, "id": "legacy-" + str(i)}
                outbox.remember(self.src, letter, delivery_report=True)
                receipt = session_relay._report(SimpleNamespace(root=self.dest, local="beta"), "alpha", letter,
                                                {"session_notification": native})
                if native["status"] != "requires_activation":
                    self.assertEqual(receipt["subject"], "xdev delivery report")
                self.assertTrue(outbox.record_report(self.src, {**receipt, "subject": subject}))
                self.assertTrue(outbox.record_report(self.src, {**receipt, "subject": session_relay._report_subject(PUBLIC)}))
                status = outbox.status(self.src, letter["id"], self.author)
                self.assertEqual(status["status"], "report_received")
                self.assertNotIn("recipe_signal", status)
