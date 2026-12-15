"""Crash and recover real SQLite files in isolated installation roots."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from src.adapters import claude, official_channel, recipe_recovery, recipes, sessions
from src.cli import main
from src.runtime import messages, wake_recovery
from tests import test_claude_unavailable_policy as fixture


CHAT = fixture.CHAT


def child(code, *paths, expected):
    result = subprocess.run([sys.executable, "-I", "-B", "-c", code, *map(str, paths)],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20)
    if result.returncode != expected:
        raise AssertionError(result.stderr.decode(errors="replace"))


def crash_writer(path):
    child("""import os, sqlite3, sys
d = sqlite3.connect(sys.argv[1])
d.execute("PRAGMA cache_size=1")
d.execute("BEGIN IMMEDIATE")
d.execute("DELETE FROM recipe_retired")
d.execute("DELETE FROM plans")
d.execute("CREATE TABLE scratch(payload)")
d.executemany("INSERT INTO scratch VALUES(zeroblob(8192))", [()] * 160)
os._exit(47)
""", path, expected=47)


class PolicyRecoveryTests(unittest.TestCase):
    setUp = fixture.UnavailablePolicyTests.setUp
    letter = fixture.UnavailablePolicyTests.letter
    retire_legacy = fixture.UnavailablePolicyTests.retire_legacy

    def decide(self, observed, *, recover=False):
        return recipes.decide(self.root, "claude", CHAT, scope=claude.RECIPE_SCOPE,
                              baseline=claude.BASELINE_RECIPE, observed=observed, allow_recovery=recover)

    def check(self):
        with patch.object(main, "_emit", side_effect=lambda value: value):
            result = main._parse_and_run(self.root, ["ai", "--check", "--client", "claude", "--session", CHAT])
        self.assertEqual(result["model_calls"], 0)
        return result["receiver_check"]

    def test_hot_rollback_worker_uses_original_once_and_preserves_retired_and_superseded(self):
        self.retire_legacy()
        for label in ("third", claude.CHANNEL_RECIPE):
            recipes.record(self.root, "claude", CHAT, scope=claude.RECIPE_SCOPE, baseline=claude.BASELINE_RECIPE,
                           observed=label, policy="permanent", accepted=True, message_id="prior-"+label)
        self.assertEqual(self.decide("third")["state"], "superseded")
        committed = recipe_recovery.read_policy(self.path, "ro")
        letters = ["fresh-original", "expired-original"]
        with closing(sqlite3.connect(self.path)) as writer:
            writer.execute("BEGIN EXCLUSIVE")
            for letter in letters:
                notice = self.letter(letter)
                blocked = sessions.notify(self.root, notice)
                self.assertEqual(blocked["policy_storage"], "busy")
                self.assertTrue(wake_recovery.remember(self.root, notice, blocked, route="local")["scheduled"])
        crash_writer(self.path)
        journal = self.path.with_name(self.path.name + "-journal")
        before = recipe_recovery.manifest(self.path.parent)
        for observation in (self.check(), recipes.list_scopes(self.root),
                            recipes.manage(self.root, "claude", scope=claude.RECIPE_SCOPE)):
            self.assertEqual(observation["policy_storage"], "hot_journal")
        self.assertEqual(recipe_recovery.manifest(self.path.parent), before)
        self.peer.assert_not_called()
        self.post.assert_not_called()
        def ack(root, letter, session, *, client, **kwargs):
            self.assertEqual((letter,session), (letters[0], CHAT))
            receipt = official_channel._receipt(root, client, session, letter)
            # Simulate a bound receipt for this dispatch, not an unrelated mailbox read.
            received = messages.handle(root, "wait", {"id": letter, "timeout": 0})["message"]["received_at"]
            event, instance, now = "a" * 32, "b" * 64, official_channel._now()
            observed = {**receipt, "state": "read", "transport_status": "transport_written",
                        "channel_event": event, "read_instance": instance, "channel_received_at": received,
                        "channel_dispatched_at": now, "channel_read_at": now, "channel_receipt_at": now}
            result = official_channel._observed(receipt, observed, event=event, received_at=received, instance=instance)
            self.assertEqual(result["read_status"], "explicit_native_tool_receipt")
            return {**result, "channel_event_id": official_channel._event_id(event)}
        self.post.side_effect = ack
        fresh = wake_recovery._now() + 10
        with patch.object(wake_recovery, "_now", return_value=fresh):
            for _ in range(2):
                self.assertEqual(wake_recovery.recover(self.root, letters[0], route="local")["status"], "wake_accepted")
        with patch.object(wake_recovery, "_now", return_value=fresh + wake_recovery.WINDOW):
            self.assertEqual(wake_recovery.recover(self.root, letters[1], route="local")["status"], "expired")
        self.assertEqual(self.post.call_count, 1)
        self.peer.assert_not_called()
        self.assertFalse(journal.exists())
        self.assertEqual(recipe_recovery.read_policy(self.path, "ro"), committed)
        self.assertEqual(self.decide(claude.BASELINE_RECIPE)["state"], "retired")
        self.assertEqual(self.decide("third")["state"], "superseded")

    def test_real_first_initializer_crash_preserves_absent_public_target(self):
        self.assertFalse(self.path.exists())
        notice = self.letter("first-original")
        with patch.object(claude, "effective_root", return_value={
                "home":None, "registration":None, "source":"default_discovery",
                "reason":"no_live_registration", "unverified_live":0}), \
                patch.object(claude, "registered_channel", return_value=False):
            blocked = sessions.notify(self.root,notice)
            self.assertTrue(wake_recovery.remember(self.root,notice,blocked,route="local")["scheduled"])
        child("""import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[2])
from src.adapters import recipes
# Interrupt the actual first transaction after its baseline DDL and before commit.
recipes.history.writing = lambda *args: os._exit(47)
recipes.record(Path(sys.argv[1]), "claude", "chat", scope="scope", baseline="old", observed="new",
               message_id="first", accepted=True)
""", self.root, Path(__file__).resolve().parents[1], expected=47)
        self.assertFalse(self.path.exists())
        self.assertFalse(self.path.with_name(self.path.name+"-journal").exists())
        self.assertEqual(self.decide(claude.BASELINE_RECIPE)["state"], "canonical")
        self.assertNotIn("recipe_state", self.decide(claude.BASELINE_RECIPE))
        def trace_ack(registration, body):
            token = hashlib.sha256(f"claude\n{CHAT}\nfirst-original".encode()).hexdigest()[:24]
            self.assertIn("wake-xdev-"+token, body)
            trace = self.host/"projects"/"session"/(CHAT+".jsonl")
            trace.parent.mkdir(parents=True)
            trace.write_text(json.dumps({"type":"user","sessionId":CHAT,"message":{"role":"user","content":body}})+"\n")
            return {"write_status":"written_unverified"}
        self.peer.side_effect = trace_ack
        for _ in range(2):
            self.assertEqual(wake_recovery.recover(self.root,notice["id"],route="local")["status"],"wake_accepted")
        self.peer.assert_called_once()
        self.post.assert_not_called()
        self.assertFalse(self.path.exists())
        self.retire_legacy()
        self.assertEqual(self.decide(claude.BASELINE_RECIPE)["state"], "retired")

    def test_empty_cannot_be_rebuilt_by_any_normal_writer_or_readiness(self):
        self.path.touch()
        for _ in range(2):
            for observation in (self.check(), recipes.list_scopes(self.root),
                                self.decide(claude.BASELINE_RECIPE, recover=True),
                                recipes.manage(self.root, "claude", scope=claude.RECIPE_SCOPE)):
                self.assertEqual(observation["policy_storage"], "empty_history_unverified")
            choices = dict(baseline="old", observed="new", scope="scope", accepted=True, message_id="m", policy="permanent")
            self.assertEqual(recipes.record(self.root,"claude",CHAT,**choices)["policy_storage"],"empty_history_unverified")
            self.assertEqual(recipes.record(self.root,"claude",CHAT,replayed=True,**choices)["policy_storage"],"empty_history_unverified")
            self.assertEqual(recipes.apply_confirmed(self.root,"claude",CHAT,"m",scope="scope",policy="permanent")["policy_storage"],
                             "empty_history_unverified")
            self.assertEqual(recipes.manage(self.root,"claude",scope="scope",action="reopen",label="old")["policy_storage"],
                             "empty_history_unverified")
        self.assertEqual(self.path.stat().st_size, 0)
        self.assertEqual(recipe_recovery.recover(self.root,quiesced=True)["status"],"empty_history_unverified")
        self.peer.assert_not_called()
        self.post.assert_not_called()

    def test_interrupted_legacy_initializer_needs_independent_first_use_confirmation(self):
        self.assertFalse(self.path.exists())
        child("""import os, sqlite3, sys
d=sqlite3.connect(sys.argv[1])
d.execute("BEGIN IMMEDIATE")
d.execute("CREATE TABLE first_schema(n)")
os._exit(47)
""", self.path, expected=47)
        before = recipe_recovery.manifest(self.path.parent)
        self.assertEqual(before[self.path.name][0], 0)
        self.assertEqual(self.decide("old", recover=True)["policy_storage"],"empty_history_unverified")
        with patch.object(recipe_recovery, "read_policy", side_effect=AssertionError("unnecessary RW open")):
            refused = recipe_recovery.recover(self.root, quiesced=True)
            self.assertEqual(refused["status"], "empty_history_unverified")
            allowed = recipe_recovery.recover(self.root, quiesced=True, confirmed_first_use=True)
        self.assertEqual(allowed["status"], "first_use_absence_restored")
        self.assertEqual(recipe_recovery.manifest(self.path.parent/allowed["backup"]), before)
        self.assertFalse(self.path.exists())

    def test_bad_header_and_ambiguous_schema_hold_without_echo_or_mutation(self):
        for case in ("integrity_check_failed", "unknown_schema"):
            with self.subTest(case=case):
                if case == "integrity_check_failed":
                    self.path.write_bytes(b"PRIVATE_SYNTHETIC_CONTENT"*200)
                else:
                    with closing(sqlite3.connect(self.path)) as db, db:
                        db.execute("CREATE TABLE PRIVATE_SYNTHETIC_CONTENT(n)")
                before = self.path.read_bytes()
                for result in (self.check(), recipes.list_scopes(self.root),
                               self.decide("old", recover=True)):
                    self.assertEqual(result["policy_storage"],case)
                    self.assertNotIn("PRIVATE_SYNTHETIC_CONTENT", json.dumps(result))
                    self.assertNotIn(self.root.name, json.dumps(result))
                self.assertEqual(self.path.read_bytes(),before)
                self.path.unlink()

    def test_maintenance_and_receiver_share_verifier_and_reject_modified_schema(self):
        self.retire_legacy()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE extra(n)")
        crash_writer(self.path)
        before=recipe_recovery.manifest(self.path.parent)
        with patch.object(recipe_recovery,"verified_policy", wraps=recipe_recovery.verified_policy) as check:
            self.assertEqual(self.decide("old",recover=True)["policy_storage"],"unknown_schema")
            self.assertEqual(recipe_recovery.recover(self.root,quiesced=True)["status"],"unknown_schema")
            self.assertEqual(check.call_count,2)
        self.assertEqual(recipe_recovery.manifest(self.path.parent),before)

    def test_identical_table_names_with_changed_definition_are_held_at_every_entry(self):
        self.retire_legacy()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("ALTER TABLE plans ADD COLUMN unrecognized INTEGER")
        original = self.path.read_bytes()
        for result in (self.check(), self.decide("old", recover=True), recipes.list_scopes(self.root),
                       recipes.record(self.root,"claude",CHAT,scope=claude.RECIPE_SCOPE,baseline="old",observed="new",
                                      message_id="no-change",accepted=True),
                       recipes.manage(self.root,"claude",scope=claude.RECIPE_SCOPE,action="reopen",label=claude.BASELINE_RECIPE)):
            self.assertEqual(result["policy_storage"], "unknown_schema")
        self.assertEqual(self.path.read_bytes(),original)

    def test_analyzed_policy_preserves_retirements_in_normal_use_and_hot_rollback(self):
        self.retire_legacy()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("ANALYZE")
            self.assertIn(recipe_recovery.ANALYZE_STAT1, recipe_recovery.checked_schema(db))
            self.assertGreater(db.execute("SELECT count(*) FROM sqlite_stat1").fetchone()[0], 0)
        self.assertNotIn("policy_storage", self.check())
        self.assertTrue(recipes.manage(self.root, "claude", scope=claude.RECIPE_SCOPE)["ok"])
        self.assertEqual(self.decide(claude.BASELINE_RECIPE)["state"], "retired")
        event = recipes.record(self.root, "claude", CHAT, scope=claude.RECIPE_SCOPE, baseline=claude.BASELINE_RECIPE,
                               observed=claude.CHANNEL_RECIPE, message_id="next-observation", accepted=True)
        self.assertEqual(event["state"], "canonical")
        self.assertNotIn("recipe_state", event)
        self.assertEqual(recipe_recovery.recover(self.root, quiesced=True)["status"], "healthy")
        committed = recipe_recovery.read_policy(self.path, "ro")
        crash_writer(self.path)
        self.assertEqual(self.check()["policy_storage"], "hot_journal")
        self.assertEqual(self.decide(claude.BASELINE_RECIPE, recover=True)["state"], "retired")
        self.assertEqual(recipe_recovery.read_policy(self.path, "ro"), committed)
        self.peer.assert_not_called()
        self.post.assert_not_called()

    def test_detached_metadata_survives_policy_writes_and_verified_hot_rollback(self):
        self.retire_legacy()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE recipe_parameters (domain INTEGER NOT NULL, label TEXT NOT NULL, "
                       "payload TEXT NOT NULL, stamp REAL NOT NULL, PRIMARY KEY(domain, label))")
            db.execute("CREATE INDEX recipe_parameters_age ON recipe_parameters(domain, stamp DESC)")
            db.execute("INSERT INTO recipe_parameters VALUES(1, ?, 'unretire', 42)", (claude.BASELINE_RECIPE,))
            db.execute("CREATE TABLE recipe_ext_review_notes (ref TEXT NOT NULL, revision INTEGER NOT NULL, "
                       "note BLOB, PRIMARY KEY(ref, revision)) STRICT")
            db.execute("CREATE UNIQUE INDEX recipe_ext_notes_revision ON recipe_ext_review_notes(revision DESC, ref ASC)")
            db.execute("INSERT INTO recipe_ext_review_notes VALUES('sample', 1, X'0001FF')")
            db.execute("CREATE TABLE recipe_ext_samples(id INTEGER PRIMARY KEY, score REAL)")
            db.execute("INSERT INTO recipe_ext_samples VALUES(5, 0.25)")
            db.execute("ANALYZE")
        self.assertEqual(self.decide(claude.BASELINE_RECIPE)["state"], "retired")
        event = recipes.record(self.root, "claude", CHAT, scope=claude.RECIPE_SCOPE, baseline=claude.BASELINE_RECIPE,
                               observed=claude.CHANNEL_RECIPE, message_id="still-authorized", accepted=True)
        self.assertEqual(event["state"], "canonical")
        self.assertEqual(recipe_recovery.recover(self.root, quiesced=True)["status"], "healthy")
        committed = recipe_recovery.read_policy(self.path, "ro")
        crash_writer(self.path)
        self.assertEqual(self.decide(claude.BASELINE_RECIPE, recover=True)["state"], "retired")
        self.assertEqual(recipe_recovery.read_policy(self.path, "ro"), committed)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT note FROM recipe_ext_review_notes").fetchone()[0], b"\0\x01\xff")
            self.assertEqual(db.execute("SELECT payload FROM recipe_parameters").fetchone()[0], "unretire")
            self.assertEqual(db.execute("SELECT score FROM recipe_ext_samples").fetchone()[0], 0.25)
            db.execute("DROP INDEX recipe_ext_notes_revision")
        self.assertNotEqual(recipe_recovery.read_policy(self.path, "ro"), committed)

    def test_all_four_known_core_layouts_allow_independent_future_names(self):
        fingerprints = set()
        for retained in (False, True):
            for receipts in (False, True):
                with self.subTest(retained=retained, receipts=receipts), closing(sqlite3.connect(":memory:")) as db:
                    for sql in recipes._DDL:
                        db.execute(sql)
                    if retained:
                        with recipes.history.writing(db, time.time()):
                            pass
                    if not receipts:
                        db.execute("DROP TABLE reactivation_receipts")
                        db.execute("DROP INDEX admissions_by_letter")
                    core = recipe_recovery.checked_schema(db)
                    fingerprints.add(hashlib.sha256(json.dumps(core, separators=(",", ":")).encode()).hexdigest())
                    db.execute("CREATE TABLE recipe_ext_another_sample(sample TEXT, count INTEGER)")
                    self.assertEqual(len(recipe_recovery.checked_schema(db)), len(core) + 1)
                    if not receipts:
                        db.execute("CREATE INDEX admissions_by_letter ON recipe_ext_another_sample(sample)")
                        with self.assertRaisesRegex(recipe_recovery.Hold, "unknown_schema"):
                            recipe_recovery.checked_schema(db)
                        db.execute("DROP INDEX admissions_by_letter")
                    for number in range(65):
                        db.execute(f"CREATE TABLE recipe_ext_overflow_{number}(sample TEXT)")
                    with self.assertRaisesRegex(recipe_recovery.Hold, "unknown_schema"):
                        recipe_recovery.checked_schema(db)
        self.assertEqual(fingerprints, recipe_recovery.SCHEMAS)

    def test_unreviewed_objects_hold_without_mutating_policy_or_hot_journal(self):
        self.retire_legacy()
        base = self.path.read_bytes()
        for ddl in (
            "CREATE UNIQUE INDEX recipe_ext_limit ON domains(canonical)",
            "CREATE INDEX ordinary_index ON evidence(letter)",
            "CREATE TABLE recipe_unrecognized(note TEXT)",
            "CREATE TABLE recipe_parameters(domain INTEGER, label TEXT)",
            "CREATE TABLE recipe_ext_related(domain INTEGER REFERENCES domains(id))",
            "CREATE TABLE recipe_ext_rowid(rowid TEXT, value TEXT)",
            "CREATE TABLE recipe_ext_nonascii(value\u00a0TEXT)",
            "CREATE TABLE recipe_ext_noid(id TEXT, PRIMARY KEY(id)) WITHOUT ROWID",
            "CREATE TABLE recipe_ext_fun(value INTEGER CHECK(value>0))",
            "CREATE TABLE recipe_ext_generated(x INTEGER, y INTEGER GENERATED ALWAYS AS (x+1))",
            "CREATE INDEX recipe_ext_expression ON recipe_ext_notes(length(note))",
            "CREATE INDEX recipe_ext_partial ON recipe_ext_notes(note) WHERE note IS NOT NULL",
            "CREATE VIEW recipe_ext_view AS SELECT note FROM recipe_ext_notes",
            "CREATE TRIGGER recipe_ext_audit AFTER INSERT ON recipe_ext_notes BEGIN SELECT 1; END",
        ):
            with self.subTest(ddl=ddl), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                state = root / "state"
                state.mkdir()
                path = state / recipe_recovery.MAIN
                path.write_bytes(base)
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute("CREATE TABLE recipe_ext_notes(note TEXT)")
                    db.execute(ddl)
                for hot in (False, True):
                    if hot:
                        crash_writer(path)
                    original = recipe_recovery.manifest(state)
                    args = {"scope": claude.RECIPE_SCOPE, "baseline": claude.BASELINE_RECIPE,
                            "observed": claude.BASELINE_RECIPE}
                    self.assertEqual(recipes.decide(root, "claude", CHAT, allow_recovery=True,
                                                    **args)["policy_storage"], "unknown_schema")
                    self.assertEqual(recipes.record(root, "claude", CHAT, accepted=True, message_id="hold",
                                                    **args)["policy_storage"], "unknown_schema")
                    self.assertEqual(recipe_recovery.recover(root, quiesced=True)["status"], "unknown_schema")
                    self.assertEqual(recipe_recovery.manifest(state), original)

    def test_analyze_does_not_hide_additional_objects_or_changed_statistics_definitions(self):
        self.retire_legacy()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("ANALYZE")
            approved = recipe_recovery.checked_schema(db)
            db.execute("CREATE TRIGGER custom_change AFTER INSERT ON plans BEGIN SELECT 1; END")
        self.assertEqual(self.check()["policy_storage"], "unknown_schema")
        self.assertEqual(recipe_recovery.recover(self.root, quiesced=True)["status"], "unknown_schema")
        for replacement in (("table", "sqlite_stat1", "sqlite_stat1", "CREATE TABLE sqlite_stat1(tbl,idx,stat,x)"),
                            ("table", "sqlite_stat5", "sqlite_stat5", "CREATE TABLE sqlite_stat5(tbl,idx,stat)"),
                            ("view", "sqlite_stat1", "sqlite_stat1", recipe_recovery.ANALYZE_STAT1[3])):
            with self.subTest(definition=replacement):
                catalog = Mock()
                catalog.execute.return_value.fetchall.return_value = [
                    replacement if row == recipe_recovery.ANALYZE_STAT1 else row for row in approved]
                with self.assertRaisesRegex(recipe_recovery.Hold, "unknown_schema"):
                    recipe_recovery.checked_schema(catalog)

    def test_preserves_concurrent_winner_when_publishing_initial_schema(self):
        self.retire_legacy()
        before = recipe_recovery.read_policy(self.path,"ro")
        recipes._initialize(self.path, 0)
        self.assertEqual(recipe_recovery.read_policy(self.path,"ro"),before)
        self.assertEqual(self.decide(claude.BASELINE_RECIPE)["state"], "retired")

    def test_competing_processes_publish_one_schema_and_keep_every_independent_receipt(self):
        code = """import sys,time
from pathlib import Path
sys.path.insert(0,sys.argv[2])
from src.adapters import recipes
root=Path(sys.argv[1])
start=float(sys.argv[4])
time.sleep(max(0,start-time.time()))
result=recipes.record(root,"claude", "chat"+sys.argv[3], scope="scope",baseline="old",observed="new",
                      message_id="mail"+sys.argv[3],accepted=True)
raise SystemExit(1 if result.get("recipe_state") else 0)
"""
        start = str(time.time()+0.5)
        workers = []
        try:
            for i in range(5):
                workers.append(subprocess.Popen([sys.executable,"-I","-B","-c",code,str(self.root),
                               str(Path(__file__).resolve().parents[1]),str(i),start]))
            self.assertEqual([process.wait(timeout=20) for process in workers], [0]*len(workers))
        finally:
            for process in workers:
                if process.poll() is None:
                    process.kill()
                process.wait()
        with closing(recipe_recovery.read_connection(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA trusted_schema").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM domains").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(DISTINCT letter) FROM evidence").fetchone()[0], 5)
            self.assertEqual(db.execute("SELECT canonical FROM domains").fetchone()[0],"new")
        self.assertEqual(list(self.path.parent.glob(".recipe-init-*")),[])

    def test_orphan_journal_never_counts_as_a_new_installation(self):
        journal = self.path.with_name(self.path.name + "-journal")
        journal.write_bytes(b"unknown interrupted storage")
        for result in (self.check(), recipes.list_scopes(self.root), self.decide("old", recover=True)):
            self.assertEqual(result["policy_storage"], "unexpected_journal_set")
        self.assertFalse(self.path.exists())
        self.assertEqual(journal.read_bytes(), b"unknown interrupted storage")
