"""Bounded observations follow the original fault. No live profile or host is contacted."""
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from src.adapters import caller_context, claude, claude_profile, codex_receiver, inprocess_cli, recipe_guidance as guide
from src.runtime import mail_contact, session_relay, ssh_mail
from tests import test_claude_profile_registration as profile_tests
from tests import test_recipe_delivery_feedback as mail_tests


CHAT = profile_tests.CHAT


class FileVersionObservation(unittest.TestCase):
    setUp = profile_tests.ProfileRegistrationTests.setUp
    opt = profile_tests.ProfileRegistrationTests.opt
    configure = profile_tests.ProfileRegistrationTests.configure
    register = profile_tests.ProfileRegistrationTests.register

    def test_checked_image_version_is_local_and_optional(self):
        self.assertTrue(self.register())
        os.environ.pop("CLAUDE_CONFIG_DIR")
        with patch.object(claude_profile, "_file_version", return_value="2.1.334") as version:
            claude.readiness(self.root, CHAT)
            version.assert_not_called()
            checked = inprocess_cli.invoke(["ai", "--check", "--client", "claude", "--session", CHAT], root=self.root)
            version.assert_called_once_with(self.process["image"])
            facts = checked["receiver_check"]["observations"]
            self.assertEqual(facts["host_version"], "2.1.334")  # fixture record claims 2.1.331
            self.assertEqual(facts["host_process"], "seen_by_receiver")
            self.assertEqual(facts["protocol"], "unobserved")
            self.assertNotIn(self.process["image"], str(checked))
            version.reset_mock()
            self.binding.return_value = {"session": profile_tests.OTHER}
            unresolved = inprocess_cli.invoke(["ai", "--check", "--client", "claude", "--session", CHAT], root=self.root)
            self.assertEqual(unresolved["receiver_check"]["observations"]["host_version"], "unobserved")
            version.assert_not_called()

    @unittest.skipUnless(sys.platform == "win32", "Windows file-version resource")
    def test_uses_public_numeric_pe_resource_without_launching(self):
        fake = self.root / "claude.exe"
        fake.write_bytes(b"no version resource")
        self.assertIsNone(claude_profile._file_version(str(fake)))
        shutil.copyfile(sys.executable, fake)
        version = claude_profile._file_version(str(fake))
        self.assertTrue(guide.numeric_version(version, local=True), version)


class PublicChecks(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "config.json").write_text('{"device":"fixture"}')

    def check(self, client):
        return inprocess_cli.invoke(["ai", "--check", "--client", client, "--session", CHAT],
                                    root=self.root)["receiver_check"]

    def test_registration_does_not_assert_a_host_process_or_a_chat_receipt(self):
        self.assertEqual(self.check("codex")["observations"]["registration"], "no_local_record")
        self.assertFalse((self.root / "state").exists())
        db_file = self.root / "state/codex-receiver/receiver.sqlite3"
        db_file.parent.mkdir(parents=True)
        with closing(sqlite3.connect(db_file)) as db, db:
            db.execute("CREATE TABLE receivers(thread TEXT PRIMARY KEY)")
            db.execute("INSERT INTO receivers VALUES (?)", (CHAT,))
        original = db_file.read_bytes()
        with patch.object(codex_receiver, "_live_host", side_effect=AssertionError("live lookup")):
            result = self.check("codex")["observations"]
        self.assertEqual(result["registration"], "local_record_present")
        self.assertEqual(result["host_process"], "unobserved")
        self.assertEqual(result["session_trace"], "unobserved")
        self.assertEqual(original, db_file.read_bytes())
        bridge = self.root / "state/workbuddy-sessions" / CHAT / "bridge.json"
        bridge.parent.mkdir(parents=True)
        bridge.write_text(json.dumps({"schema": "xdev.workbuddy-bridge.v1", "session_id": CHAT,
                                     "state": "loaded", "observed_at_ms": int(time.time() * 1000)}))
        workbuddy = self.check("workbuddy")["observations"]
        self.assertEqual(workbuddy["registration"], "recent_bridge_record")
        self.assertEqual(workbuddy["protocol"], "xdev.workbuddy-bridge.v1")
        self.assertEqual(workbuddy["host_process"], "unobserved")

    def test_public_dsh_and_official_queue_results(self):
        for status, expected in (("receiver_registered", "live_record"),
                                 ("host_resolves_on_delivery", "checked_on_delivery")):
            facts = guide.basic_check("dsh", CHAT, {"status": status})["observations"]
            self.assertEqual(facts["registration"], expected)
            self.assertEqual(facts["protocol"], "xdev.dsh-bridge.v1")
        queue = guide.basic_check("claude", CHAT, {"reason": "receiver_root_unverified",
                                  "queue_registration": "registered"})
        self.assertEqual(queue["observations"]["protocol"], "xdev.official-channel.v1")
        self.assertEqual(queue["observation"], "unconfirmed")

    def test_full_and_condensed_feedback_are_rescrubbed_and_the_old_wire_stays_honest(self):
        diff = {"expected": "legacy-trace-v1", "observed": "unverified-live-version"}
        private = "private-value"
        detail = {"reason": "host_contract_changed", "can_retry_after_check": True,
                  "drift_diff": {**diff, "private": private},
                  "receiver_check": {"inspect": [private], "observations": {
                      "registration": "live_record", "host_version": "2.1.334", "protocol": private}}}
        public = mail_contact.native_recipe_signal({"recipe_feedback": detail}, "claude")
        self.assertEqual(guide.signal(public), public)
        viewed = guide.sender_feedback(public, "claude", CHAT, "letter")
        self.assertEqual(viewed["drift_diff"], diff)
        self.assertEqual(viewed["receiver_check"]["observations"]["host_version"], "2.1.334")
        self.assertNotIn(private, json.dumps(viewed))
        for unsafe in ("192.168.1.2", "2.1.1-private", "01.2.3", "65536.1.1", {}, ["2.1.3"]):
            public["observations"]["host_version"] = unsafe
            view = guide.sender_feedback(public, "claude", CHAT, "letter")
            self.assertEqual(view["receiver_check"]["observations"]["host_version"], "unobserved")
        legacy = session_relay.report_signal(session_relay._report_subject(detail))
        view = guide.sender_feedback(legacy, "claude", CHAT, "letter")
        self.assertNotIn("drift_diff", view)
        self.assertEqual(set(view["receiver_check"]["observations"].values()), {"unobserved"})

    def test_adapter_failures_report_only_observed_facts(self):
        missing = {"status": "requires_activation", "error_code": "DSH_SESSION_NOT_BOUND"}
        self.assertIsNone(mail_contact.native_recipe_signal(missing, "codex"))
        report = mail_contact.native_recipe_signal(missing, "dsh")
        self.assertEqual(report["observations"]["registration"], "unlisted_in_live_receiver")
        profile = {"status": "requires_receiver_binding", "submitted": False, "error_code": "CLAUDE_OFFICIAL_CHANNEL_REQUIRED",
                   "diagnostic_code": "profile_seen_use_official_channel"}
        report = mail_contact.native_recipe_signal(profile, "claude")
        self.assertEqual(report["reason"], "placement_not_supported")
        self.assertEqual(report["observations"], {"host_process": "seen_by_receiver", "registration": "live_record"})
        uncertain = {"outcome": "unknown", "error_code": "OPENCODE_TIMEOUT"}
        self.assertIsNone(mail_contact.native_recipe_signal(uncertain, "opencode"))
        for activity, trace in (("active", "listed_active"), ("idle", None)):
            report = mail_contact.native_recipe_signal({**uncertain, "observed_before_submit": activity}, "opencode")
            self.assertEqual(report["observations"].get("session_trace"), trace)
            self.assertEqual(report["observations"]["host_process"], "answered_activity_check")
            self.assertFalse(report["can_retry_after_check"])


class StructuredDelivery(unittest.TestCase):
    setUp = mail_tests.RecipeDeliveryTests.setUp

    def test_same_envelope_local_status_and_paired_ssh_only_keep_public_fields(self):
        diff = {"expected": "legacy-trace-v1", "observed": "unverified-live-version"}
        native = {**mail_tests.NATIVE, "recipe_feedback": {**mail_tests.PUBLIC, "drift_diff": diff,
                  "observations": {"registration": "live_record", "host_version": "2.1.334", "path": "private-value"}}}
        with (patch("src.adapters.sessions.discover", return_value={"status": "not_available"}),
              patch("src.adapters.sessions.notify", return_value=native) as notify):
            sender, target = "session-" + CHAT, "session-" + profile_tests.OTHER
            with caller_context.bind_dsh(sender):
                sent = inprocess_cli.invoke(["msg", "send", "--to", "alpha", "--client", "dsh", "--session", target,
                    "--id", "local-g02", "--text", "fixture", "--wait-reply", "0", "--queue"], root=self.src)
                status = inprocess_cli.invoke(["msg", "status", "local-g02"], root=self.src)
            for item in (sent, status):
                view = item["follow_up"]["recipe_feedback"]
                self.assertEqual(view["drift_diff"], diff)
                self.assertEqual(view["receiver_check"]["observations"]["host_version"], "2.1.334")
                self.assertNotIn("private-value", json.dumps(view))

            def paired(service, action, payload):
                return ssh_mail.receive(self.dest, "alpha", {"expected_device": "beta", "service": service,
                                                            "action": action, "payload": payload})
            paired("msg", "deliver", self.letter)
            for _ in range(2):
                view = paired("ai", "notify", self.notice)["recipe_feedback"]
                self.assertEqual(view["drift_diff"], diff)
                self.assertEqual(view["observations"]["registration"], "live_record")
                self.assertNotIn("private-value", json.dumps(view))
            self.assertEqual(notify.call_count, 2)
