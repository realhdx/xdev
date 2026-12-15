"""R06: a recorded placement, a recovery and a replay are not new arrival events.

Use real temporary mailboxes and the in-process sender. Host notifications and
background scheduling are replaced, and moving the clock never sleeps.
"""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.adapters import caller_context, inprocess_cli, sessions
from src.cli import contact
from src.runtime import mail_contact, messages, session_relay, transport, wake_recovery, wake_worker


T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
AUTHOR = "a1111111-1111-4111-8111-111111111111"
CHAT = "c2222222-2222-4222-8222-222222222222"
SESSIONS = {"codex": CHAT, "dsh": "session-" + CHAT, "opencode": "ses_r06"}
ACKS = {
    "codex": {"delivery_mode": "send_now", "admission_evidence": "native_send_now_accepted"},
    "dsh": {"delivery_mode": "steer", "admission": {"accepted": True, "api": "sessionController.prompt"}},
    "opencode": {"delivery_mode": "steer", "delivery": "steer",
                 "admission_evidence": "native_session_prompt_accepted"},
}
REJECTED = {"ok": False, "status": "requires_activation"}


class RecoveryRows(unittest.TestCase):
    """Old recovery rows may have a position but no evidence of arrival time."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "state").mkdir()
        self.db = self.enterContext(closing(wake_recovery._open(self.root)))

    def put(self, mid, raw):
        with self.db:
            self.db.execute(
                "INSERT INTO wakes(id,route,peer,notice,state,due,expires,result) "
                "VALUES (?,'local','station','{}','wake_accepted',100,999,?)", (mid, raw))

    def test_prior_placement_never_exports_a_scheduler_or_replay_time(self):
        for scope in ("current_turn", "original_session", "next_turn"):
            self.put(scope, json.dumps({"delivery_receipt": {"scope": scope}}))
            self.assertEqual(wake_recovery.observation(self.root, scope), {"placement": scope})
            self.assertEqual(wake_recovery._check_wakes_row_for_legacy(self.db, scope), "accepted")
        self.put("state-only", None)
        self.assertEqual(wake_recovery.observation(self.root, "state-only"), {})
        self.assertEqual(wake_recovery._check_wakes_row_for_legacy(self.db, "state-only"), "accepted")

    def test_conflicting_or_broken_payload_never_lends_a_placement_or_allows_resubmission(self):
        receipt = {"delivery_receipt": {"scope": "current_turn"}}
        for mid, raw in (
            ("foreign", json.dumps({**receipt, "id": "different-letter"})),
            ("wrong-state", json.dumps({**receipt, "status": "wake_unconfirmed"})),
            ("invalid", "{bad"), ("empty", "{}"), ("array", "[]"),
            ("bad-receipt", '{"delivery_receipt":null}'),
            ("bad-scope", '{"delivery_receipt":{"scope":[]}}'),
        ):
            self.put(mid, raw)
            self.assertEqual(wake_recovery.observation(self.root, mid), {}, mid)
            self.assertEqual(wake_recovery._check_wakes_row_for_legacy(self.db, mid), "unknown", mid)


class RecoveryCausality(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "config.json").write_text(json.dumps({"device": "station", "peers": {}}))
        self.seconds = 1
        for module, method, value in (
            (transport, "home", self.root), (inprocess_cli, "runtime_metadata", {}),
            (caller_context, "current", {"source": "unbound", "status": "unbound"}),
            (caller_context, "cli_address_hint", None), (contact, "observe", {}),
            (wake_worker, "resume", "no_work"), (wake_recovery, "_ready", True),
            (session_relay, "_schedule_recovery", {"status": "none", "scheduled": False}),
        ):
            self.enterContext(patch.object(module, method, return_value=value))
        self.host = self.enterContext(patch.object(sessions, "notify", return_value=REJECTED))
        self.enterContext(patch.object(mail_contact, "now", side_effect=self.stamp))
        self.enterContext(patch.object(messages, "_timestamp", side_effect=self.stamp))
        self.enterContext(patch.object(wake_recovery, "_now", side_effect=lambda: T0.timestamp() + self.seconds))

    def stamp(self):
        return (T0 + timedelta(seconds=self.seconds)).isoformat(timespec="milliseconds")

    def send(self, mid, client):
        return inprocess_cli.invoke([
            "msg", "send", "--to", "station", "--id", mid, "--from-client", "codex",
            "--from-session", AUTHOR, "--client", client, "--session", SESSIONS[client],
            "--text", "fixture", "--intent", "request_reply"], root=self.root)

    def status(self, mid):
        return inprocess_cli.invoke(["msg", "status", mid, "--as-client", "codex", "--as-session", AUTHOR],
                                    root=self.root)

    def check_unconfirmed(self, result, state="accepted"):
        self.assertEqual(result["delivery"]["state"], state)
        wake = result["recipient_wake_outcome"]
        self.assertEqual(wake["woken"], "unconfirmed", wake)
        self.assertNotIn("announced_at", wake)

    def test_recovery_then_repeat_does_not_acquire_a_wake_time(self):
        for client, session in SESSIONS.items():
            mid = "r06-recovered-" + client
            self.seconds = 1
            self.host.return_value = REJECTED
            self.assertEqual(self.send(mid, client)["delivery"]["state"], "pending_wake")
            notice = {"id": mid, "client": client, "session": session}
            if client != "codex":
                notice["steer"] = True
            self.assertTrue(wake_recovery.remember(self.root, notice, REJECTED, route="local")["scheduled"])
            self.seconds = 30
            self.host.return_value = {"ok": True, "status": "admitted", **ACKS[client]}
            recovered = wake_recovery.recover(self.root, mid, route="local")
            self.assertEqual(recovered["status"], "wake_accepted")
            self.assertEqual(wake_recovery.observation(self.root, mid), {"placement": "current_turn"})
            self.host.reset_mock()
            self.check_unconfirmed(self.status(mid))
            self.seconds = 300
            repeated = self.send(mid, client)
            self.assertEqual(repeated["inbox_status"], "duplicate")
            self.check_unconfirmed(repeated)
            self.check_unconfirmed(self.status(mid))
            self.seconds = 305
            target = {"client": client, "session": session, "device": "station"}
            messages.handle(self.root, "receipt", {"id": mid, "reader_endpoint": target})
            self.check_unconfirmed(self.status(mid), "read")
            self.host.assert_not_called()

    def test_confirmed_first_send_does_not_restart_on_a_suppressed_repeat(self):
        self.host.return_value = {"ok": True, "status": "admitted", **ACKS["codex"]}
        mid = "r06-immediate"
        first = self.send(mid, "codex")
        self.assertIs(first["recipient_wake_outcome"]["woken"], True)
        first_time = first["recipient_wake_outcome"]["announced_at"]
        self.seconds = 300
        self.check_unconfirmed(self.status(mid))
        self.check_unconfirmed(self.send(mid, "codex"))
        after = self.status(mid)
        self.check_unconfirmed(after)
        self.assertEqual(after["recipient_wake_outcome"]["admitted_at"], first_time)
        self.host.assert_called_once()

    def test_a_new_real_admission_on_a_retry_is_not_the_original_arrival(self):
        for elapsed in (10, 300):
            mid = "r06-refused-" + str(elapsed)
            self.seconds = 1
            self.host.reset_mock()
            self.host.return_value = REJECTED
            self.assertEqual(self.send(mid, "codex")["delivery"]["state"], "pending_wake")
            self.seconds += elapsed
            self.host.return_value = {"ok": True, "status": "admitted", **ACKS["codex"]}
            retry = self.send(mid, "codex")
            self.assertEqual(retry["inbox_status"], "duplicate")
            self.assertEqual(self.host.call_count, 2)
            self.check_unconfirmed(retry)
            self.check_unconfirmed(self.status(mid))
