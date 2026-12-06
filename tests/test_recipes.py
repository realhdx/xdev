import concurrent.futures
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from src.adapters import recipes


class RecipesTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def decide(self, observed="new", session="one", *, client="alpha", scope="default"):
        return recipes.decide(self.root, client, session, scope=scope, baseline="old", observed=observed)

    def result(self, message, observed="new", session="one", *, accepted=True, client="alpha", scope="default", **kw):
        return recipes.record(self.root, client, session, scope=scope, baseline="old", observed=observed,
                              message_id=message, accepted=accepted, **kw)

    def apply(self, message, session="one", policy="permanent"):
        return recipes.apply_confirmed(self.root, "alpha", session, message, scope="default", policy=policy)

    def test_ordinary_hit_and_failed_first_trial_write_nothing(self):
        self.assertEqual(self.decide("old")["state"], "canonical")
        self.assertFalse(self.decide()["matched"])
        self.assertTrue(self.result("a", "old")["matched"])
        self.assertFalse(self.result("b", accepted=False, policy="permanent")["matched"])
        self.assertFalse((self.root / "state").exists())

    def test_three_distinct_admissions_include_two_sessions(self):
        self.assertEqual(self.result("a")["state"], "candidate")
        self.assertTrue(self.result("a")["duplicate"])
        self.assertFalse(self.result("b")["promoted"])
        result = self.result("c", session="two")
        self.assertTrue(result["promoted"])
        self.assertEqual(self.decide("old")["state"], "superseded")
        self.assertEqual(self.result("historical-hit", "old", session="three")["state"], "superseded")
        self.assertEqual(self.decide()["state"], "canonical")

    def test_three_new_letters_can_reverse_a_promotion_in_either_direction(self):
        for cycle, route in enumerate(("new", "old", "new")):
            with self.subTest(cycle=cycle):
                if cycle:
                    self.assertEqual(self.decide(route)["state"], "superseded")
                letters = [(f"{cycle}-{i}", route, f"chat-{i%2}") for i in range(3)]
                with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
                    results = list(pool.map(lambda entry: self.result(*entry), letters * 3))
                self.assertEqual(sum(r["promoted"] for r in results), 1)
                self.assertEqual(self.decide(route)["state"], "canonical")
                for mid, _, sid in letters:
                    self.assertTrue(self.apply(mid, sid)["duplicate"])
                    self.assertFalse(self.result(mid, route, sid, policy="permanent")["promoted"])

    def test_superseded_requalification_restarts_after_competition_failure_or_temporary(self):
        self.result("select", policy="permanent")
        for index, interrupt in enumerate((
                lambda: self.result("main-hit"),
                lambda: self.result("alternate-hit", "third"),
                lambda: self.result("miss", "old", accepted=False),
                lambda: self.result("local-only", "old", "exception", policy="temporary"))):
            self.assertFalse(self.result(f"begin-{index}", "old", "one")["promoted"])
            self.assertFalse(self.result(f"continue-{index}", "old", "two")["promoted"])
            interrupt()
            self.assertEqual(self.decide("old", "two")["state"], "superseded")
        self.assertFalse(self.result("fresh1", "old")["promoted"])
        self.assertFalse(self.result("fresh2", "old", "two")["promoted"])
        self.assertTrue(self.result("fresh3", "old")["promoted"])

    def test_group_id_can_have_two_chat_receipts_but_contributes_one_original_and_one_chat(self):
        self.result("select", policy="permanent")
        self.result("group", "old", "one")
        other_chat = self.result("group", "old", "two")
        self.assertFalse(other_chat["duplicate"] or other_chat["promoted"])
        self.assertIsNone(self.apply("group", "bystander"))
        self.assertFalse(self.result("independent", "old", "one")["promoted"])
        self.assertFalse(self.result("still-one-chat", "old", "one")["promoted"])
        self.assertTrue(self.result("another-original", "old", "two")["promoted"])

    def test_migration_keeps_old_evidence_ineligible_even_with_a_fresh_temporary_override(self):
        self.result("candidate")
        self.result("old-proof", "old")
        self.result("selected", policy="permanent")
        path = self.root / "state/adapter-recipes.sqlite3"
        # Recreate the old schema, which recorded admissions and supersession but no epoch for operator evidence.
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("DROP TABLE reactivation_receipts")
            db.execute("DROP INDEX admissions_by_letter")
        self.assertFalse(self.apply("old-proof")["promoted"])
        self.assertTrue(self.result("old-proof", "old", policy="permanent")["duplicate"])
        self.assertEqual(self.result("fresh-exception", "old", policy="temporary")["state"], "temporary")
        self.assertFalse(self.apply("old-proof")["promoted"])
        self.assertFalse(self.result("old-proof", "old", policy="permanent")["promoted"])
        self.assertTrue(self.apply("fresh-exception")["promoted"])
        self.assertEqual(self.decide("old")["state"], "canonical")
        self.assertFalse(self.apply("selected")["promoted"])

    def test_operator_can_only_reactivate_current_post_retirement_proof_from_the_exact_chat(self):
        self.result("select", policy="permanent")
        self.result("revoked", "old")
        self.result("rejection", "old", accepted=False)
        self.assertFalse(self.apply("revoked")["promoted"])
        self.result("interrupted", "old")
        self.result("main")
        self.assertFalse(self.apply("interrupted")["promoted"])
        self.result("current", "old", session="other")
        self.assertIsNone(self.apply("current", "one"))
        self.assertTrue(self.apply("current", "other")["promoted"])

    def test_preledger_host_replays_cannot_create_evidence_or_promote_after_retirement(self):
        self.assertTrue(self.result("before-db", "old", replayed=True)["duplicate"])
        self.assertTrue(self.result("before-db", replayed=True, policy="permanent")["duplicate"])
        self.assertFalse((self.root / "state").exists())
        self.result("select", policy="permanent")
        for i, policy in enumerate(("candidate", "permanent", "temporary")):
            cached = self.result(f"before-db-{i}", "old", f"chat-{i}", replayed=True, policy=policy)
            self.assertEqual(cached["state"], "superseded")
            self.assertFalse(cached["promoted"])
            self.assertIsNone(self.apply(f"before-db-{i}", f"chat-{i}"))
        self.result("fresh", "old", "one")
        self.assertFalse(self.result("cache", "old", "two", replayed=True)["promoted"])
        self.assertFalse(self.result("fresh2", "old", "two")["promoted"])
        self.assertTrue(self.result("fresh3", "old")["promoted"])

    def test_replay_may_apply_existing_eligible_proof_but_cannot_borrow_it(self):
        self.result("known")
        conflict = self.result("known", "third", replayed=True, policy="permanent")
        self.assertTrue(conflict["evidence_conflict"])
        self.assertFalse(self.result("known", session="two", replayed=True, policy="permanent")["promoted"])
        self.assertTrue(self.result("known", replayed=True, policy="permanent")["promoted"])

    def test_same_session_cannot_promote_until_second_verified_instance(self):
        self.result("a")
        self.result("b", instance="first-process")
        self.result("c", instance="first-process")
        self.assertEqual(self.decide()["state"], "candidate")
        self.assertTrue(self.result("d", instance="second-process")["promoted"])

    def test_canonical_admission_breaks_observation_streak(self):
        self.result("a")
        self.result("b", session="two")
        self.result("stable", "old")
        self.assertFalse(self.result("c", session="two")["promoted"])
        # Re-reading the existing canonical receipt cannot interrupt the new run.
        self.assertTrue(self.result("stable", "old")["duplicate"])
        self.assertFalse(self.result("d")["promoted"])
        self.assertTrue(self.result("e")["promoted"])

    def test_candidate_failure_discards_plan_and_streak(self):
        self.result("a")
        self.result("b", session="two")
        self.assertFalse(self.result("c", accepted=False)["matched"])
        self.assertFalse(self.decide()["matched"])
        self.assertFalse(self.result("c")["promoted"])  # Definitive later acceptance of the same ID.
        self.assertFalse(self.result("d", session="two")["promoted"])
        self.assertTrue(self.result("e")["promoted"])

    def test_competing_candidates_do_not_pool_successes(self):
        self.result("a")
        self.result("b", session="two")
        self.result("c", observed="other")
        self.assertFalse(self.result("d", session="two")["promoted"])
        self.assertFalse(self.result("e")["promoted"])
        self.assertTrue(self.result("f")["promoted"])

    def test_temporary_matches_only_one_chat_and_expires(self):
        with patch.object(recipes.time, "time", return_value=1000):
            self.result("a", policy="temporary", ttl_seconds=10)
            self.assertTrue(self.decide()["matched"])
            self.assertFalse(self.decide(session="two")["matched"])
            self.assertEqual(self.result("b")["state"], "temporary")
        with patch.object(recipes.time, "time", return_value=1010):
            self.assertFalse(self.decide()["matched"])
            self.assertEqual(self.decide("old")["state"], "canonical")

    def test_local_permanent_reuses_exact_current_proof_once(self):
        self.result("a", policy="temporary")
        result = self.result("a", policy="permanent")
        self.assertTrue(result["promoted"] and result["duplicate"])
        self.assertFalse(self.result("a", policy="permanent")["promoted"])
        self.assertTrue(self.result("b", observed="next", policy="permanent")["promoted"])
        self.assertFalse(self.result("a", policy="permanent")["promoted"])
        self.assertEqual(self.decide()["state"], "superseded")

    def test_an_existing_letter_cannot_attest_to_another_recipe(self):
        self.result("a")
        self.result("b", "other")
        conflict = self.result("a", observed="other", policy="permanent")
        self.assertTrue(conflict["evidence_conflict"])
        self.assertFalse(conflict["promoted"])
        self.assertEqual(self.decide("other")["state"], "candidate")
        self.assertEqual(self.decide("old")["state"], "canonical")

    def test_local_permanent_new_evidence_and_isolated_scopes(self):
        self.assertTrue(self.result("a", policy="permanent")["promoted"])
        self.assertFalse(self.decide(scope="second-profile")["matched"])
        self.assertFalse(self.decide(client="beta")["matched"])
        with patch.object(recipes, "_path", return_value=self.root / "another-db"):
            self.assertFalse(self.decide()["matched"])

    def test_concurrent_retries_contribute_one_admission(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
            events = list(pool.map(self.result, ["concurrent"] * 10))
        self.assertEqual(sum(not result["duplicate"] for result in events), 1)
        self.assertFalse(self.result("b", session="two")["promoted"])
        self.assertTrue(self.result("c")["promoted"])

    def test_concurrent_different_admissions_promote_only_once(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
            events = list(pool.map(lambda n: self.result(str(n), session=f"session-{n}"), range(6)))
        self.assertEqual(sum(result["promoted"] for result in events), 1)
        self.assertEqual(self.decide()["state"], "canonical")

    def test_invalid_labels_and_provenance_values_dont_write(self):
        for kwargs in ({"observed": "../somewhere"}, {"ttl_seconds": 0}, {"policy": "execute"},
                       {"accepted": 1}, {"replayed": 1}, {"message": ""}, {"session": "bad\n"}, {"instance": []}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.result(**{"message": "a", **kwargs})
        self.assertFalse((self.root / "state").exists())

    def test_unusable_history_keeps_baseline_and_preserves_file(self):
        path = self.root / "state/adapter-recipes.sqlite3"
        path.parent.mkdir()
        original = b"damaged local database" * 128
        path.write_bytes(original)
        for decision in (self.decide(), self.result("confirmed", policy="permanent")):
            self.assertEqual(decision["recipe_state"], "history_unavailable")
            self.assertFalse(decision["matched"] or decision["promoted"])
        self.assertEqual(self.decide("old")["state"], "canonical")
        self.assertEqual(path.read_bytes(), original)
