import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from src.runtime import mail_lifecycle, messages, wake_recovery as wake


SESSION = "session-00000000-0000-4000-8000-000000000002"
REJECTED = {"ok": False, "status": "requires_activation"}
QUEUED = {"ok": True, "status": "queued"}


class WakeRecovery(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "config.json").write_text(json.dumps({"device": "station", "peers": {"peer": {"ssh": "test"}}}))
        self.now = time.time()
        self.clock = self.enterContext(patch.object(wake, "_now", side_effect=lambda: self.now))
        self.author = {"device": "peer", "client": "reviewer", "session": "sender"}
        self.target = {"device": "station", "client": "dsh", "session": SESSION}

    def letter(self, mid, *, mode="queue", **change):
        envelope = {"id": mid, "from": "peer", "to": "station", "text": "original body",
                    "kind": "message", "envelope_version": 2, "sender_endpoint": self.author,
                    "recipient_identity": self.target,
                    "recipient_endpoint": self.target | ({"delivery": "queue"} if mode == "queue" else {}),
                    **change}
        messages.handle(self.root, "deliver", envelope)
        return {"id": mid, "session": SESSION, "client": "dsh", **({"steer": True} if mode == "steer" else {})}

    def test_readiness_transition_then_concurrent_recovery_sends_only_original_notice(self):
        notice = self.letter("transition")
        for _ in range(2):
            self.assertTrue(wake.remember(self.root, notice, REJECTED, route="local")["scheduled"])
        self.assertEqual(wake.next_due(self.root, routes=["local"]), self.now)
        with patch.object(wake, "_ready", return_value=False), patch.object(wake.sessions, "notify") as called:
            self.assertTrue(wake.recover(self.root, "transition", route="local")["scheduled"])
            called.assert_not_called()
        self.now = wake.next_due(self.root)
        with patch.object(wake, "_ready", return_value=True), patch.object(wake.sessions, "notify", return_value=QUEUED) as native:
            with ThreadPoolExecutor(max_workers=6) as pool:
                list(pool.map(lambda _: wake.recover(self.root, "transition", route="local"), range(12)))
            native.assert_called_once_with(self.root, notice)
            self.assertFalse(wake.remember(self.root, notice, REJECTED, route="local")["scheduled"])
            self.assertEqual(wake.recover(self.root, "transition", route="local")["status"], "wake_accepted")
            self.assertEqual(wake.observation(self.root, "transition"), {"placement": "next_turn"})
            self.assertIsNone(wake.next_due(self.root))
        source = messages.handle(self.root, "wait", {"id": "transition", "timeout": 0})["message"]
        self.assertIsNone(source["read_at"])

    def test_no_automatic_notice_without_definite_rejection_or_for_inform_and_invite(self):
        for i, result in enumerate((QUEUED, {"ok": True, "status": "admitted"},
                                    {"status": "unknown"}, REJECTED | {"outcome": "unknown"},
                                    REJECTED | {"submitted": True}, REJECTED | {"original_accepted": True})):
            self.assertFalse(wake.remember(self.root, self.letter(str(i)), result, route="local")["scheduled"])
        for intent in ("inform", "invite"):
            self.assertFalse(wake.remember(self.root, self.letter(intent, communication_intent=intent),
                                           REJECTED, route="local")["scheduled"])
        self.assertIsNone(wake.next_due(self.root))
        notice = self.letter("mismatch")
        self.assertFalse(wake.remember(self.root, notice | {"session": "session-00000000-0000-4000-8000-000000000003"},
                                       REJECTED, route="local")["scheduled"])
        self.assertFalse(wake.remember(self.root, notice | {"steer": True}, REJECTED, route="local")["scheduled"])

    def test_read_and_recall_and_other_route_acceptance_end_recovery(self):
        for action in ("read", "recall", "accepted"):
            notice = self.letter(action)
            wake.remember(self.root, notice, REJECTED, route="local")
            if action == "read":
                messages.handle(self.root, "receipt", {"id": action, "reader_endpoint": self.target})
            elif action == "recall":
                result = mail_lifecycle.apply(self.root, {"op": "recall", "id": action, "actor": self.author},
                                              authenticated_peer="peer", expected_target=self.target)
                self.assertTrue(result["ok"])
            else:
                wake.remember(self.root, notice, QUEUED, route="ssh-mail", peer="peer")
            with patch.object(wake.sessions, "notify") as native:
                self.assertFalse(wake.recover(self.root, action, route="local")["scheduled"])
                native.assert_not_called()

    def test_device_level_read_does_not_represent_the_original_chat(self):
        notice = self.letter("device-read")
        wake.remember(self.root, notice, REJECTED, route="local")
        # Legacy device reads have a timestamp but no attributed reader.
        stored = messages.handle(self.root, "wait", {"id": notice["id"], "timeout": 0})
        stored["message"]["read_at"] = stored["message"]["received_at"]
        with (patch.object(messages, "handle", return_value=stored), patch.object(wake, "_ready", return_value=True),
              patch.object(wake.sessions, "notify", return_value=QUEUED) as native):
            self.assertEqual(wake.recover(self.root, notice["id"], route="local")["status"], "wake_accepted")
            native.assert_called_once_with(self.root, notice)

    def test_local_and_recovery_check_legacy_relay_and_relay_checks_legacy_recovery(self):
        import sqlite3
        first = self.letter("legacy-relay")
        saved = {"ok": True, "status": "queued", "delivery_receipt": {"scope": "next_turn"}}
        with closing(sqlite3.connect(self.root / "state/session-relay.sqlite3")) as db, db:
            db.execute("CREATE TABLE notices(id TEXT PRIMARY KEY,result TEXT)")
            db.execute("INSERT INTO notices VALUES (?,?)", (first["id"], json.dumps(saved)))
        for source in ("local", "github", "recovery"):
            self.assertEqual(wake.reserve_admission(self.root, first["id"], source=source), (None, "accepted"))
        second = self.letter("legacy-recovered")
        wake.remember(self.root, second, REJECTED, route="local")
        with closing(wake._open(self.root)) as db, db:
            db.execute("UPDATE wakes SET state='wake_unconfirmed' WHERE id=?", (second["id"],))
        for source in ("local", "github", "relay"):
            self.assertEqual(wake.reserve_admission(self.root, second["id"], source=source), (None, "unknown"))

    def test_only_a_trusted_pre_host_conflict_can_schedule_an_unchosen_branch(self):
        event = {"status": "native_not_attempted_conflict", "submitted": False}
        self.assertFalse(wake.remember(self.root, self.letter("adapter-shaped"), event, route="local")["scheduled"])
        self.assertTrue(wake.remember(self.root, self.letter("verified-conflict"), event, route="local",
                                      admission_conflict=True)["scheduled"])
        self.assertFalse(wake.remember(self.root, self.letter("unknown-outcome"), {**event, "outcome": "unknown"},
                                       route="local", admission_conflict=True)["scheduled"])

    def test_other_route_admission_during_attempt_prevents_rearming_a_refusal(self):
        notice = self.letter("parallel-acceptance")
        wake.remember(self.root, notice, REJECTED, route="local")
        def alternate_route(*unused):
            wake.remember(self.root, notice, QUEUED, route="ssh-mail", peer="peer")
            return REJECTED
        with patch.object(wake, "_ready", return_value=True), patch.object(wake.sessions, "notify", side_effect=alternate_route):
            self.assertFalse(wake.recover(self.root, notice["id"], route="local")["scheduled"])
            self.assertIsNone(wake.next_due(self.root))

    def test_restricted_route_checks_current_policy_and_bound_peer_again(self):
        notice = self.letter("policy")
        self.assertFalse(wake.remember(self.root, notice, REJECTED, route="ssh-mail", peer="station")["scheduled"])
        self.assertTrue(wake.remember(self.root, notice, REJECTED, route="ssh-mail", peer="peer")["scheduled"])
        self.assertIsNone(wake.next_due(self.root, routes=["local"]))
        with patch.object(wake, "_ready", return_value=True), patch.object(wake.sessions, "notify", return_value=QUEUED) as native:
            wake.tick(self.root, route="ssh-mail", allows=lambda peer, end: False)
            native.assert_not_called()
            self.now = wake.next_due(self.root)
            allowed = lambda peer, end: peer == "peer" and end["session"] == SESSION
            self.assertEqual(wake.recover(self.root, "policy", route="ssh-mail", peer="station", allows=allowed)["status"], "not_tracked")
            self.assertEqual(wake.tick(self.root, route="ssh-mail", allows=allowed)["items"][0]["status"], "wake_accepted")
            native.assert_called_once()

    def test_uncertain_native_write_or_crash_reservation_never_replayed(self):
        for mid in ("timeout", "crash"):
            notice = self.letter(mid)
            wake.remember(self.root, notice, REJECTED, route="local")
            if mid == "crash":
                with closing(wake._open(self.root)) as db, db:
                    db.execute("UPDATE wakes SET state='claimed' WHERE id=?", (mid,))
            with patch.object(wake, "_ready", return_value=True), patch.object(wake.sessions, "notify", side_effect=TimeoutError) as native:
                wake.recover(self.root, mid, route="local")
                wake.remember(self.root, notice, REJECTED, route="local")
                wake.tick(self.root, route="local")
                self.assertEqual(native.call_count, 0 if mid == "crash" else 1)
            self.assertEqual(wake.observation(self.root, mid), {})

    def test_confirmed_before_write_refusal_may_be_revisited_but_expiry_stops_probes(self):
        notice = self.letter("unavailable", mode="steer")
        wake.remember(self.root, notice, REJECTED, route="local")
        with patch.object(wake, "_ready", return_value=True), patch.object(wake.sessions, "notify", return_value=REJECTED) as native:
            result = wake.recover(self.root, notice["id"], route="local")
            self.assertTrue(result["scheduled"])
            self.assertGreater(wake.next_due(self.root), self.now)
            self.now += wake.WINDOW + 1
            self.assertEqual(wake.tick(self.root, route="local")["items"][0]["status"], "expired")
            self.assertIsNone(wake.next_due(self.root))
            native.assert_called_once_with(self.root, notice)

    def test_restorable_cold_dsh_does_not_require_an_active_agent_first(self):
        from src.adapters import dsh
        notice = self.letter("cold-dsh")
        wake.remember(self.root, notice, REJECTED, route="local")
        listed = {"profile": "listed", "sessions": [SESSION], "pid": 33, "directory": self.root / "listed",
                  "features": ["steer", "promote"]}
        resolver = {**listed, "profile": "resolver", "sessions": [], "discovery": "active_original"}
        operations = []

        def host(binding, frame, call_id):
            self.assertEqual(frame["session"], SESSION)
            operations.append(frame["op"])
            if frame["op"] in {"inspect", "resolve_original"}:
                if "resolve_original" in operations:
                    return {"status": "ready", "active": True, "running": False}
                return {"status": "requires_activation", "active": False, "submitted": False}
            return {"accepted": True, "api": "sessionController.prompt"}

        with (patch.object(dsh, "_live_bindings", return_value=[listed, resolver]),
              patch.object(dsh, "_exchange", side_effect=host)):
            self.assertEqual(wake.tick(self.root, route="local")["items"][0]["status"], "wake_accepted")
            self.assertEqual(wake.tick(self.root, route="local")["processed"], 0)
        self.assertEqual(operations, ["inspect", "inspect", "resolve_original", "inspect", "notify"])

    def test_new_app_registered_after_delivery_runs_its_real_host_command_without_another_send(self):
        from tests.test_portable_receivers import HOST
        endpoint = {"device": "station", "client": "example-app", "session": "room"}
        self.letter("first-contact", mode="steer", recipient_identity=endpoint, recipient_endpoint=endpoint)
        notice = {"client": "example-app", "session": "room", "id": "first-contact", "steer": True}
        wake.remember(self.root, notice, REJECTED, route="local")
        self.assertTrue(wake.tick(self.root, route="local")["items"][0]["scheduled"])
        program, log = self.root / "host.py", self.root / "receipt.jsonl"
        program.write_text(HOST, encoding="utf-8")
        config = self.root / "config.json"
        settings = json.loads(config.read_text())
        settings["session_hosts"] = {"example-app": {"argv": [sys.executable, str(program), str(log), "ok"]}}
        config.write_text(json.dumps(settings))
        self.now = wake.next_due(self.root)
        self.assertEqual(wake.tick(self.root, route="local")["items"][0]["status"], "wake_accepted")
        self.assertEqual(wake.observation(self.root, "first-contact"), {"placement": "current_turn"})
        received = json.loads(log.read_text())
        self.assertEqual((received["message_id"], received["session"]), ("first-contact", "room"))
        self.assertNotIn("text", received)
