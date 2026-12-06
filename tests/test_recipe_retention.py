from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from src.adapters import recipe_history as history, recipes


class RecipeRetentionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "state" / "adapter-recipes.sqlite3"
        self.clock = self.enterContext(patch.object(recipes.time, "time", return_value=1000))

    def record(self, letter, route="alt", chat="first", *, scope="example", **options):
        return recipes.record(self.root, "client", chat, scope=scope, baseline="base", observed=route,
                              message_id=letter, accepted=options.pop("accepted", True), **options)

    def decide(self, route, chat="first", *, scope="example"):
        return recipes.decide(self.root, "client", chat, scope=scope, baseline="base", observed=route)

    def manage(self, action="list", label=None, *, scope="example"):
        return recipes.manage(self.root, "client", scope=scope, action=action, label=label, baseline="base")

    def test_read_only_inventory_and_pagination_of_legacy_scopes(self):
        self.assertEqual(recipes.list_scopes(self.root)["scopes"], [])
        self.assertFalse(self.manage()["domain_capacity"]["registered"])
        self.assertFalse(self.path.exists())
        self.path.parent.mkdir()
        with closing(sqlite3.connect(self.path)) as db, db:
            for sql in recipes._DDL:
                db.execute(sql)
            db.executemany("INSERT INTO domains(client,scope,canonical) VALUES ('client',?,'base')",
                           ((f"scope-{i}",) for i in range(70)))
            db.execute("INSERT INTO plans VALUES (1,'alt','candidate')")
        before = self.path.read_bytes()
        page = recipes.list_scopes(self.root)
        self.assertEqual(len(page["scopes"]), 64)
        rest = recipes.list_scopes(self.root, client="client", after_id=page["next_after_id"])
        self.assertEqual([r["id"] for r in rest["scopes"]], list(range(65, 71)))
        self.assertIsNone(rest["next_after_id"])
        self.assertEqual(recipes.list_scopes(self.root, client="other")["scopes"], [])
        self.assertEqual(self.manage(scope="scope-0")["candidates"][0]["retention_since"], None)
        self.assertEqual(self.path.read_bytes(), before)
        self.record("fresh", "base", scope="scope-0")
        self.assertEqual(self.manage(scope="scope-0")["candidates"][0]["retention_since"], 1000)

    def test_ttl_and_limits_are_per_phase_and_do_not_shorten_an_independent_chat_override(self):
        self.record("temp", "alt", "private", policy="temporary", ttl_seconds=60)
        for i, label in enumerate(("alt", "next", "last")):
            self.record(f"candidate-{i}", label)
        self.assertEqual(self.decide("alt")["state"], "unmatched")
        self.assertEqual(self.decide("alt", "private")["state"], "temporary")
        self.assertEqual(self.manage()["counts"]["candidates"], 2)
        self.clock.return_value = 1060
        self.assertFalse(self.decide("alt", "private")["matched"])
        self.clock.return_value = 1000 + history.CANDIDATE_TTL
        self.assertEqual(self.manage()["counts"]["candidates"], 0)
        self.assertFalse(self.record("candidate-1", "next", replayed=True, policy="permanent")["promoted"])
        for i in range(6):
            self.record(f"choose-{i}", f"primary-{i}", policy="permanent")
        self.assertEqual(len(self.manage()["history"]), history.HISTORY)
        self.clock.return_value += history.HISTORY_TTL
        self.assertEqual(self.manage()["history"], [])
        self.assertEqual(self.decide("primary-5")["state"], "canonical")
        self.assertFalse(self.record("choose-4", "primary-4", replayed=True, policy="permanent")["promoted"])

    def test_explicit_retirement_reopen_and_exact_release_preserve_other_scope(self):
        self.record("one")
        self.record("peer", scope="peer")
        self.assertEqual(self.manage("retire", "base")["status"], "canonical_protected")
        self.assertEqual(self.manage("retire", "missing")["status"], "recipe_not_found")
        self.assertEqual(self.manage("retire", "alt")["status"], "retired")
        self.assertFalse(self.manage("retire", "alt")["changed"])
        self.assertEqual(self.manage("release", "alt")["status"], "canonical_mismatch")
        self.assertEqual(self.manage("release", "base")["status"], "scope_protected")
        self.assertFalse(self.record("new", policy="permanent")["matched"])
        self.assertEqual(self.decide("alt")["state"], "retired")
        self.assertTrue(self.decide("alt", scope="peer")["matched"])
        self.assertEqual(self.manage("reopen", "alt")["status"], "reopened")
        self.assertFalse(self.record("one", replayed=True, policy="permanent")["promoted"])
        self.assertFalse(self.decide("alt")["matched"])
        self.record("explicit", policy="temporary", ttl_seconds=10)
        self.assertEqual(self.manage("release", "base")["status"], "scope_protected")
        self.clock.return_value += 10
        self.assertEqual(self.manage("release", "base")["status"], "scope_released")
        self.assertEqual(recipes.list_scopes(self.root)["scopes"][0]["scope"], "peer")
        self.assertEqual(self.manage()["counts"]["evidence"], 0)
        self.assertTrue(self.decide("alt", scope="peer")["matched"])
        self.assertTrue(self.record("one", replayed=True, policy="permanent")["duplicate"])
        self.assertFalse(self.manage()["domain_capacity"]["registered"])

    def test_domain_capacity_and_tombstone_capacity_never_evict_existing_selection(self):
        with patch.object(history, "DOMAINS", 2), patch.object(history, "RETIREMENTS", 2):
            self.record("a")
            self.record("b", scope="other")
            self.assertEqual(self.record("c", scope="new")["recipe_state"], "history_capacity")
            self.assertEqual(self.decide("alt", scope="new")["recipe_state"], "history_capacity")
            capacity = self.manage(scope="new")["domain_capacity"]
            self.assertEqual((capacity["used"], capacity["full"], capacity["registered"]), (2, True, False))
            for label in ("alt", "second"):
                self.record("proof-" + label, label)
                self.assertTrue(self.manage("retire", label)["ok"])
            self.record("third", "third")
            self.assertEqual(self.manage("retire", "third")["status"], "retirement_capacity")
            self.assertEqual(self.manage()["retired"], ["alt", "second"])
            self.manage("release", "base", scope="other")
            self.assertEqual(self.record("c", scope="new")["state"], "candidate")
            self.assertEqual(self.manage()["retired"], ["alt", "second"])

    def test_evidence_capacity_protects_exact_streak_and_primary_from_group_delivery_and_failures(self):
        with patch.object(history, "EVIDENCE", 12):
            self.record("one")
            self.record("two")
            # Group delivery to multiple chats is one original letter; its copies
            # must neither advance the streak nor evict the two independent originals.
            for i in range(20):
                self.record("two", chat=f"group-{i}")
            self.assertLessEqual(self.manage()["counts"]["evidence"], 12)
            self.assertTrue(self.record("three", chat="different")["promoted"])
            for i in range(25):
                self.record(f"failure-{i}", accepted=False)
            self.assertLessEqual(self.manage()["counts"]["evidence"], 12)
            with closing(sqlite3.connect(self.path)) as db:
                rows = db.execute("SELECT letter FROM evidence WHERE accepted=1").fetchall()
            letters = {row[0] for row in rows}
            self.assertTrue({recipes._identity(item) for item in ("one", "two", "three")} <= letters)
            self.assertTrue(self.record("before-history", replayed=True)["duplicate"])

    def test_old_large_ledger_migrates_in_place_and_old_writes_remain_visible(self):
        self.path.parent.mkdir()
        with closing(sqlite3.connect(self.path)) as db, db:
            for sql in recipes._DDL:
                db.execute(sql)
            db.execute("INSERT INTO domains VALUES (1,'client','example','base')")
            db.execute("INSERT INTO plans VALUES (1,'alt','candidate')")
            db.execute("INSERT INTO evidence VALUES (1,?,?, 'alt',1)",
                       (recipes._identity("first"), recipes._identity("original")))
            db.executemany("INSERT INTO evidence VALUES (1,'chat',?,'base',0)",
                           ((str(i),) for i in range(2500)))
            db.execute("INSERT INTO reactivation_receipts VALUES (1,'chat','orphan','alt')")
        self.record("hit", "base")
        self.assertLessEqual(self.manage()["counts"]["evidence"], history.EVIDENCE)
        self.assertEqual(self.manage()["counts"]["reactivation"], 0)
        with closing(sqlite3.connect(self.path)) as db, db:
            # Same positional statement as the old writer; no new required column.
            db.execute("INSERT OR REPLACE INTO plans VALUES (1,'legacy','candidate')")
            db.execute("INSERT INTO evidence VALUES (1,?,?, 'legacy',1)",
                       (recipes._identity("first"), recipes._identity("from-old")))
            count = db.execute("SELECT COUNT(*) FROM evidence").fetchone()[0]
            self.assertEqual(db.execute("SELECT COUNT(*) FROM recipe_evidence_dates").fetchone()[0], count)
        self.assertEqual(self.decide("legacy")["state"], "candidate")
        self.assertTrue(self.record("from-old", "legacy", replayed=True, policy="permanent")["promoted"])

    def test_downgraded_writer_cannot_erase_retirement_or_hide_the_latest_eligible_primary(self):
        self.record("known")
        self.manage("retire", "alt")
        with closing(sqlite3.connect(self.path)) as db, db:
            # A downgraded writer can still populate its own columns and does
            # not know about retirements. The upgraded reader keeps the decision.
            db.execute("UPDATE domains SET canonical='eligible' WHERE id=1")
            db.execute("UPDATE domains SET canonical='alt' WHERE id=1")
            db.execute("INSERT OR REPLACE INTO plans VALUES (1,'eligible','superseded')")
            db.execute("INSERT OR REPLACE INTO exceptions VALUES (1,?,'alt',3000)", (recipes._identity("first"),))
            db.execute("INSERT INTO evidence VALUES (1,?,?, 'alt',1)",
                       (recipes._identity("first"), recipes._identity("legacy-blocked")))
        self.assertEqual(self.decide("eligible")["state"], "canonical")
        self.assertEqual(self.decide("alt")["state"], "retired")
        self.assertEqual(self.manage("reopen", "alt")["canonical"], "eligible")
        self.assertFalse(self.record("legacy-blocked", policy="permanent", replayed=True)["promoted"])
        self.assertTrue(self.record("new-after-reopening", policy="permanent")["promoted"])

    def test_concurrent_retirement_and_promotions_never_leave_a_blocked_primary(self):
        self.record("start")
        with ThreadPoolExecutor(max_workers=8) as workers:
            pending = [workers.submit(self.manage, "retire", "alt") for _ in range(4)]
            pending += [workers.submit(self.record, f"race-{i}", policy="permanent") for i in range(4)]
            for item in pending:
                self.assertNotIn("history_unavailable", item.result().values())
        result = self.manage()
        self.assertNotIn(result["canonical"], result["retired"])
        self.assertTrue(result["canonical"] == "alt" or result["retired"] == ["alt"])

    def test_retired_observation_and_replaced_chat_exception_cannot_supply_later_proof(self):
        self.record("old", policy="temporary")
        self.record("replace", "other", policy="temporary")
        self.record("restore", "alt", policy="temporary")
        self.assertFalse(self.record("old", "alt", replayed=True, policy="permanent")["promoted"])
        self.assertTrue(self.record("restore", "alt", replayed=True, policy="permanent")["promoted"])
        self.record("mark", "retired")
        self.manage("retire", "retired")
        self.record("a", "next")
        self.record("b", "next", "two")
        self.record("blocked", "retired")
        self.assertFalse(self.record("c", "next")["promoted"])
        self.manage("reopen", "retired")
        self.record("eligible", "retired")
        self.assertFalse(self.record("blocked", "retired", replayed=True, policy="permanent")["promoted"])
