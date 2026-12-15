"""Physical Claude policy decisions with temporary SQLite stores and no real host."""

from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from src.adapters import claude, official_channel, recipe_guidance, recipes, sessions
from src.runtime import messages, session_relay, wake_recovery


CHAT = "00000000-0000-4000-8000-000000000191"


class UnavailablePolicyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root.joinpath("state").mkdir()
        self.root.joinpath("config.json").write_text('{"device":"station","peers":{"peer":{"ssh":"fixture"}}}')
        self.path = self.root / "state/adapter-recipes.sqlite3"
        self.host = self.root / "fixture-host"
        self.enterContext(patch.dict("os.environ", {key: "" for key in claude.ROOT_VARIABLES}))
        self.enterContext(patch("src.adapters.codex_receiver._private"))
        self.enterContext(patch.object(claude, "effective_root", return_value={
            "home": self.host, "registration": {"version": claude.VERSION}, "source": "default_discovery",
            "reason": None, "unverified_live": 0}))
        self.peer = self.enterContext(patch.object(claude, "_write_bounded", side_effect=AssertionError("host write")))
        self.post = self.enterContext(patch.object(official_channel, "_submit_locked", side_effect=AssertionError("host write")))
        self.registration = self.enterContext(patch.object(claude, "registered_channel", return_value=True))

    def retire_legacy(self):
        recipes.record(self.root, "claude", CHAT, scope=claude.RECIPE_SCOPE, baseline=claude.BASELINE_RECIPE,
                       observed=claude.CHANNEL_RECIPE, accepted=True, policy="permanent", message_id="previous")
        result = recipes.manage(self.root, "claude", scope=claude.RECIPE_SCOPE, action="retire", label=claude.BASELINE_RECIPE)
        self.assertEqual(result["status"], "retired")

    def letter(self, identifier, intent="request_reply"):
        messages.handle(self.root, "deliver", {"id": identifier, "from": "peer", "to": "station", "text": "fixture",
            "envelope_version": 2, "communication_intent": intent, "sender_endpoint": {
                "device": "peer", "client": "codex", "session": CHAT}, "recipient_endpoint": {
                "device": "station", "client": "claude", "session": CHAT, "delivery": "queue"}})
        return {"id": identifier, "client": "claude", "session": CHAT}

    def test_exclusive_lock_never_overrides_retirement_and_worker_resumes_only_original(self):
        self.retire_legacy()
        notice = self.letter("locked")
        with closing(sqlite3.connect(self.path)) as writer:
            writer.execute("BEGIN EXCLUSIVE")
            self.assertEqual(sessions.readiness(self.root, "claude", CHAT, allow_queue=True),
                             {"state": "incomplete", "reason": "recipe_policy_unverified", "policy_storage": "busy"})
            blocked = sessions.notify(self.root, notice)
            self.assertFalse(blocked["submitted"])
            self.assertEqual(blocked["diagnostic_code"], "recipe_policy_unverified")
            signal = recipe_guidance.signal(blocked["recipe_feedback"])
            self.assertEqual(signal, {"reason": "recipe_policy_unverified", "can_retry_after_check": True})
            self.assertEqual(session_relay.report_signal(session_relay._report_subject(signal)), signal)
            self.assertNotIn("receiver_cli_args", blocked["recipe_feedback"])
            self.assertTrue(wake_recovery.remember(self.root, notice, blocked, route="local")["scheduled"])
            self.assertTrue(wake_recovery.recover(self.root, "locked", route="local")["scheduled"])
            self.registration.assert_not_called()
            self.peer.assert_not_called()
            self.post.assert_not_called()
        self.assertEqual(claude.recipe_route_states(self.root, CHAT)["legacy"], "retired")
        self.assertEqual(claude.route_readiness(self.root, CHAT)["reason"], "legacy_recipe_retired")
        # The original queue is eligible once the policy is readable again.
        clock = wake_recovery._now() + 30
        self.post.side_effect = None
        self.post.return_value = {"ok": False, "status": "unknown", "outcome": "unknown"}
        with patch.object(wake_recovery, "_now", return_value=clock):
            result = wake_recovery.recover(self.root, "locked", route="local")
            self.assertEqual(result["status"], "wake_unconfirmed")
            wake_recovery.recover(self.root, "locked", route="local")
        self.post.assert_called_once()
        self.assertEqual(self.post.call_args.args[1:3], ("locked", CHAT))
        self.peer.assert_not_called()

    def test_hot_journal_does_not_change_decisions_until_sqlite_can_recover(self):
        self.retire_legacy()
        workload = """import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute("PRAGMA cache_size=1")
db.execute("BEGIN IMMEDIATE")
db.execute("CREATE TABLE fixture_content(n INTEGER, content BLOB)")
db.executemany("INSERT INTO fixture_content VALUES(?, zeroblob(8192))", ((i,) for i in range(400)))
os._exit(0)
"""
        subprocess.run([sys.executable, "-I", "-B", "-c", workload, str(self.path)], check=True, timeout=20)
        journal = self.path.with_name(self.path.name + "-journal")
        self.assertTrue(journal.is_file())
        self.assertEqual(claude.recipe_route_states(self.root, CHAT)["recipe_state"], "history_unavailable")
        blocked = claude.route_readiness(self.root, CHAT, allow_queue=True)
        self.assertEqual(blocked["policy_storage"], "hot_journal")
        self.assertTrue(journal.is_file())
        self.peer.assert_not_called()
        self.post.assert_not_called()
        self.assertEqual(claude.recipe_route_states(self.root, CHAT, allow_recovery=True)["legacy"], "retired")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_schema WHERE name='fixture_content'").fetchone())
        self.assertEqual(claude.recipe_route_states(self.root, CHAT)["legacy"], "retired")

    def test_first_use_capacity_and_pinned_profile_keep_prior_routes(self):
        self.assertFalse(self.path.exists())
        self.assertEqual(claude.route_readiness(self.root, CHAT)["state"], "ready")
        self.assertFalse(self.path.exists())
        with patch.object(claude, "_submit_legacy", return_value={"status": "fixture"}) as legacy:
            self.assertEqual(claude.submit(self.root, "first", CHAT)["status"], "fixture")
            self.assertTrue(legacy.called)
        self.path.write_bytes(b"damaged fixture history")
        for profile in (None, str(self.host)):
            with patch.dict("os.environ", {"XDEV_CLAUDE_HOME": str(self.host) if profile is None else ""}), \
                    patch.object(claude, "recipe_route_states", side_effect=AssertionError("wrong scope")), \
                    patch.object(claude, "_submit_legacy", return_value={"status": "fixture"}):
                self.assertEqual(claude.route_readiness(self.root, CHAT, profile)["state"], "ready")
                self.assertEqual(claude.submit(self.root, "pinned", CHAT, claude_home=profile)["status"], "fixture")
        with patch.object(recipes, "decide", return_value={"state": "canonical", "recipe_state": "history_capacity"}):
            self.assertEqual(claude.route_readiness(self.root, CHAT)["state"], "ready")

    def test_exact_prior_evidence_or_uncertainty_wins_without_body_or_host_write(self):
        self.path.write_bytes(b"damaged fixture history")
        identifier = "exact-trace"
        token = hashlib.sha256(f"claude\n{CHAT}\n{identifier}".encode()).hexdigest()[:24]
        trace = self.host / "projects" / "session" / (CHAT + ".jsonl")
        trace.parent.mkdir(parents=True)
        trace.write_text(json.dumps({"type": "user", "sessionId": CHAT, "message": {"role": "user",
            "content": f"[xdev external AI notice wake-xdev-{token}] fixture"}})+"\n")
        with patch.object(messages, "handle", side_effect=AssertionError("read new body")):
            matched = claude.submit(self.root, identifier, CHAT)
            self.assertEqual(matched["evidence"], "original_trace_user_marker")
            self.assertTrue(official_channel.legacy_prior(self.root, identifier, CHAT, client="claude")["original_accepted"])
            self.assertEqual(claude.submit(self.root, identifier, CHAT)["status"], "already_admitted")
            self.assertFalse(claude.submit(self.root, "other-id", CHAT, allow_registered_channel=True)["submitted"])
            with closing(claude._admissions(self.root)) as db, db:
                db.execute("INSERT INTO admissions VALUES (?,?,?,?,0)", (CHAT, "pending", str(self.host), "prior"))
            self.assertEqual(claude.submit(self.root, "pending", CHAT)["outcome"], "unknown")
            prior = {"ok": False, "status": "unknown", "outcome": "unknown", "message_id": "channel-pending"}
            with patch.object(official_channel, "channel_prior", return_value=prior):
                self.assertTrue(claude.submit(self.root, "channel-pending", CHAT)["backend_switch_blocked"])
        self.peer.assert_not_called()
        self.post.assert_not_called()

    def test_missing_unreadable_and_uninitialized_storage_are_distinct(self):
        self.assertNotIn("recipe_state", claude.recipe_route_states(self.root, CHAT))
        for reason in (PermissionError("fixture"), NotADirectoryError("fixture")):
            broken_path = Mock()
            broken_path.stat.side_effect = reason
            with patch.object(recipes, "_path", return_value=broken_path):
                self.assertEqual(claude.recipe_route_states(self.root, CHAT)["legacy"], "unverified")
        self.path.touch()
        self.assertEqual(claude.route_readiness(self.root, CHAT)["reason"], "recipe_policy_unverified")
        self.assertFalse(self.path.stat().st_size)

    def test_inform_and_invite_do_not_start_a_policy_recovery(self):
        self.path.write_bytes(b"damaged fixture history")
        for intent in ("inform", "invite"):
            notice = self.letter(intent, intent)
            blocked = sessions.notify(self.root, notice)
            self.assertFalse(blocked["submitted"])
            self.assertFalse(wake_recovery.remember(self.root, notice, blocked, route="local")["scheduled"])
        self.assertFalse((self.root / "state/claude-admissions.sqlite3").exists())
        self.peer.assert_not_called()
        self.post.assert_not_called()

    def test_failure_to_write_learning_does_not_change_verified_admission(self):
        evidence = {"ok": True, "status": "admitted", "evidence": "original_trace_user_marker"}
        with patch.object(claude, "_submit_legacy", return_value=evidence) as submit, \
                patch.object(recipes, "record", side_effect=sqlite3.OperationalError("fixture write failure")):
            result = claude.submit(self.root, "confirmed", CHAT)
            # P4 (1): the result also names the route it took.
            self.assertEqual(result, {**evidence, "recipe_state": "history_unavailable",
                                      "route_taken": {"route": "legacy_pipe"}})
            submit.assert_called_once()
            self.post.assert_not_called()

    def test_blocked_policy_distinguishes_uncheckable_prior_from_verified_marker_cache_failure(self):
        self.path.write_bytes(b"damaged fixture history")
        with patch.object(messages, "handle", side_effect=AssertionError("read new body")), \
                patch.object(claude, "effective_root", side_effect=OSError("fixture check unavailable")):
            unknown = claude.submit(self.root, "unknown-prior", CHAT)
            self.assertEqual((unknown["status"], unknown["outcome"]), ("unknown", "unknown"))
            self.assertEqual(wake_recovery.native_admission_state(unknown, "send_now", "unknown"), "unknown")
        with patch.object(messages, "handle", side_effect=AssertionError("read new body")), \
                patch.object(claude, "_trace_marker", return_value={"evidence": "original_trace_user_marker"}), \
                patch.object(claude, "_admissions", side_effect=sqlite3.OperationalError("fixture cache unavailable")):
            observed = claude.submit(self.root, "verified-prior", CHAT)
            self.assertEqual((observed["status"], observed["evidence"], observed["admission_ledger"]),
                             ("already_admitted", "original_trace_user_marker", "unverified"))
        self.peer.assert_not_called()
        self.post.assert_not_called()
