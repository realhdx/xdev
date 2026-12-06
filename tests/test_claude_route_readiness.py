"""Claude's two physical routes share eligibility between local checks and wake recovery."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.adapters import claude, recipes
from src.cli import main
from src.runtime import messages, wake_recovery


CHAT = "b892c591-a310-462d-9ee9-ccb076111111"


class ClaudeRouteReadiness(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "config.json").write_text('{"device":"station"}', encoding="utf-8")
        self.enterContext(patch.dict("os.environ", {var: "" for var in claude.ROOT_VARIABLES}))
        self.enterContext(patch.object(main, "_emit", side_effect=lambda value: value))
        self.legacy = self.enterContext(patch.object(claude, "effective_root"))
        self.legacy.return_value = {"registration": None, "reason": "no_live_registration"}
        self.channel = self.enterContext(patch.object(claude, "registered_channel", return_value=False))
        self.enterContext(patch.object(claude, "submit", side_effect=AssertionError("unexpected submission")))

    def retire(self, route):
        params = {"scope": claude.RECIPE_SCOPE, "baseline": claude.BASELINE_RECIPE}
        # Only non-primary labels can be retired. Create the required real history.
        recipes.record(self.root, "claude", CHAT, observed=claude.CHANNEL_RECIPE, message_id="setup",
                       accepted=True, policy="permanent" if route == claude.BASELINE_RECIPE else "candidate", **params)
        result = recipes.manage(self.root, "claude", action="retire", label=route, **params)
        self.assertTrue(result["ok"], result)

    def check(self, *args):
        result = main._parse_and_run(self.root, ["ai", "--check", "--client", "claude", "--session", CHAT, *args])
        self.assertEqual(result["model_calls"], 0)
        return result["receiver_check"]

    def wake(self, identifier, queue, *, profile=None):
        endpoint = {"device": "station", "client": "claude", "session": CHAT}
        if queue:
            endpoint["delivery"] = "queue"
        if profile:
            endpoint["claude_home"] = profile
        messages.handle(self.root, "deliver", {"id": identifier, "from": "peer", "to": "station",
                        "envelope_version": 2, "text": "check", "recipient_endpoint": endpoint})
        return wake_recovery._ready(self.root, {"id": identifier, "client": "claude", "session": CHAT,
                                               **({"claude_home": profile} if profile else {})})

    def test_retired_channel_registration_cannot_make_offline_chat_ready(self):
        self.retire(claude.CHANNEL_RECIPE)
        self.channel.return_value = True
        check = self.check("--queue")
        self.assertEqual(check["policy_excludes"], "official_channel")
        self.assertEqual(check["reason"], "no_live_registration")
        self.assertNotEqual(check["observation"], "ready_to_attempt")
        self.assertFalse(self.wake("q1", True))
        self.channel.assert_not_called()
        self.legacy.return_value = {"registration": object(), "reason": None}
        self.assertEqual(self.check("--queue")["observation"], "ready_to_attempt")
        self.assertTrue(self.wake("q2", True))

    def test_retired_live_legacy_needs_an_allowed_registered_alternative(self):
        self.retire(claude.BASELINE_RECIPE)
        self.legacy.return_value = {"registration": object(), "reason": None}
        blocked = self.check()
        self.assertEqual((blocked["reason"], blocked["observation"]), ("legacy_recipe_retired", "route_retired"))
        self.assertIn("recipe list", blocked["inspect"][0])
        local_return = main._return_view(self.root, {"device": "station", "client": "claude", "session": CHAT})
        self.assertEqual(local_return["receiver_check"], blocked)
        self.assertFalse(self.wake("instant", False))
        self.legacy.assert_not_called()
        self.assertEqual(self.check("--queue")["reason"], "no_host_receiver")
        self.assertFalse(self.wake("waiting", True))
        self.channel.return_value = True
        accepted = self.check("--queue")
        self.assertEqual((accepted["observation"], accepted["placement"]), ("ready_to_attempt", "queue"))
        self.assertTrue(self.wake("exact-queue", True))
        self.assertFalse(self.wake("instant-two", False))
        # The independently bound queue still works after the old route becomes
        # ambiguous. Changing the requested delivery mode would not be allowed.
        self.legacy.return_value = {"registration": None, "reason": "ambiguous_original_trace"}
        self.assertEqual(self.check("--queue")["placement"], "queue")
        self.assertTrue(self.wake("exact-queue-ambiguous-legacy", True))
        self.assertEqual(self.check()["reason"], "legacy_recipe_retired")

    def test_unresolved_old_route_keeps_registered_fallback_unconfirmed(self):
        self.channel.return_value = True
        definite = {"registration": None, "reason": "no_live_registration"}
        self.legacy.return_value = {"registration": None, "reason": "receiver_root_unverified"}
        params = {"baseline": claude.BASELINE_RECIPE, "scope": claude.RECIPE_SCOPE,
                  "observed": claude.CHANNEL_RECIPE, "accepted": True}
        for policy_state in ("unmatched", "candidate", "superseded"):
            if policy_state == "candidate":
                recipes.record(self.root, "claude", CHAT, message_id="candidate", **params)
            if policy_state == "superseded":
                recipes.record(self.root, "claude", CHAT, message_id="preferred", policy="permanent", **params)
                recipes.record(self.root, "claude", CHAT, message_id="restore-default", policy="permanent",
                               **{**params, "observed": claude.BASELINE_RECIPE})
            with self.subTest(policy_state=policy_state):
                self.assertEqual(claude.recipe_route_states(self.root, CHAT)["channel"], policy_state)
                checked = self.check("--queue")
                self.assertEqual((checked["observation"], checked["queue_registration"]), ("unconfirmed", "registered"))
                self.assertEqual(checked["reason"], "receiver_root_unverified")
                self.assertNotIn("placement", checked)
                for reason in claude.AMBIGUOUS_ROOT:
                    with patch.object(claude, "effective_root", return_value={"registration": None, "reason": reason}):
                        self.assertFalse(self.wake(policy_state + "-" + reason, True))
                with patch.object(claude, "effective_root", return_value=definite):
                    self.assertTrue(self.wake(policy_state + "-offline", True))
                with patch.object(claude, "effective_root", return_value={"registration": object(), "reason": None}):
                    native = self.check("--queue")
                    self.assertEqual(native["observation"], "ready_to_attempt")
                    self.assertNotIn("placement", native)

    def test_preferred_official_queue_is_independent_of_old_root(self):
        self.channel.return_value = True
        self.legacy.side_effect = AssertionError("old root is immaterial for an independently selected queue")
        for policy in ("temporary", "permanent"):
            with self.subTest(policy=policy):
                recipes.record(self.root, "claude", CHAT, scope=claude.RECIPE_SCOPE, baseline=claude.BASELINE_RECIPE,
                               observed=claude.CHANNEL_RECIPE, message_id=policy, accepted=True, policy=policy)
                check = self.check("--queue")
                self.assertEqual((check["observation"], check["placement"]), ("ready_to_attempt", "queue"))
                self.assertTrue(self.wake(policy + "-queue", True))

    def test_failed_official_probe_and_version_mismatch_are_separate_from_policy(self):
        self.retire(claude.BASELINE_RECIPE)
        self.legacy.return_value = {"registration": None, "unverified_live": 1, "reason": "no_live_registration"}
        check = self.check("--queue")
        self.assertEqual((check["reason"], check["policy_excludes"]), ("live_registration_unverified_version", "legacy"))
        self.assertEqual(check["observations"]["host_version"], "unobserved")
        self.assertEqual(check["queue_registration"], "missing")
        self.channel.side_effect = ValueError("synthetic ambiguous receiver")
        check = self.check("--queue")
        self.assertEqual(check["reason"], "channel_binding_unverified")
        self.assertFalse(self.wake("unverified-queue", True))

    def test_default_history_does_not_change_explicit_private_profile(self):
        self.retire(claude.BASELINE_RECIPE)
        self.legacy.return_value = {"registration": object(), "reason": None}
        self.channel.return_value = True
        private = str(self.root / "private-profile")
        with patch.object(claude, "recipe_route_states", side_effect=AssertionError("default profile consulted")):
            check = self.check("--queue", "--claude-home", private)
            self.assertEqual(check["observation"], "ready_to_attempt")
            self.assertNotIn("placement", check)
            self.assertTrue(self.wake("private-address", True, profile=private))
        self.channel.assert_not_called()
