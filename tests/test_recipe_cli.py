"""Exercise local policy ownership and one-address read-only diagnostics."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.adapters import recipe_guidance as guide
from src.cli import main
from src.runtime import cli_result, messages, session_relay


CHAT = "3dc88c0e-8f41-454d-8d01-11f2a117439e"


class RecipeCliTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "config.json").write_text('{"device":"workstation"}', encoding="utf-8")
        self.enterContext(patch.dict(main.os.environ, {"CODEX_THREAD_ID": ""}))
        self.enterContext(patch.object(main, "_emit", side_effect=lambda result: result))

    def letter(self, *, queue=True, profile=None, device="workstation", identifier="letter"):
        endpoint = {"device": device, "client": "claude", "session": CHAT}
        if queue:
            endpoint["delivery"] = "queue"
        if profile:
            endpoint["claude_home"] = profile
        messages.handle(self.root, "deliver", {"envelope_version": 2, "id": identifier, "from": "peer",
                        "to": device, "text": "fixture", "recipient_endpoint": endpoint,
                        "recipient_identity": messages.normalize_participant(endpoint)})

    def ai(self, *args):
        return main._parse_and_run(self.root, ["ai", "--client", "claude", "--session", CHAT, *args])

    def test_local_recheck_preserves_declared_profile_mode_and_scopes_policy_to_this_call(self):
        profile = r"C:\Example\Selected"
        self.letter(profile=profile)
        def accept(root, notice, selected_mode):
            self.assertEqual((notice["claude_home"], notice["id"], selected_mode), (profile, "letter", "queue"))
            self.assertEqual(guide.policy_for("claude", CHAT, "letter"), "temporary")
            self.assertEqual(guide.policy_for("claude", CHAT, "other"), "candidate")
            return {"ok": False, "status": "unknown"}
        with patch.object(session_relay, "notify_local", side_effect=accept) as host:
            self.ai("--recipe-policy", "temporary", "--", "letter")
            host.assert_called_once()
        self.assertEqual(guide.policy_for("claude", CHAT, "letter"), "candidate")

    def test_remote_call_mode_override_profile_override_and_foreign_mail_fail_before_dispatch(self):
        self.letter()
        self.letter(device="elsewhere", identifier="foreign")
        with patch.object(session_relay, "notify_local") as host:
            for flags in (["--queue", "letter"], ["--claude-home", r"C:\Other", "letter"], ["foreign"]):
                with self.subTest(flags=flags), self.assertRaises(ValueError):
                    self.ai("--recipe-policy", "permanent", *flags)
            with cli_result.capture(), self.assertRaises(ValueError):
                self.ai("--recipe-policy", "permanent", "letter")
            host.assert_not_called()

    def test_confirmed_letter_can_set_a_policy_without_reentering_the_host(self):
        from src.adapters import recipes
        self.letter()
        recipes.record(self.root, "claude", CHAT, scope="local-default", baseline="legacy-trace-v1",
                       observed="official-channel-v1", message_id="letter", accepted=True)
        with patch.object(session_relay, "notify_local") as host:
            temporary = self.ai("--recipe-policy", "temporary", "letter")
            result = self.ai("--recipe-policy", "permanent", "letter")
            repeated = self.ai("--recipe-policy", "permanent", "letter")
        self.assertEqual(temporary["recipe"]["state"], "temporary")
        self.assertTrue(result["recipe"]["promoted"])
        self.assertFalse(repeated["recipe"]["promoted"])
        self.assertEqual(result["host_submissions"], 0)
        host.assert_not_called()

    def test_explicit_check_returns_only_redacted_clues_and_does_not_resume_or_register(self):
        (self.root / "state").mkdir()
        (self.root / "state" / "wake-recovery.sqlite3").touch()
        with patch.object(main, "_return_readiness", return_value={"return_session_status": "binding_unverified",
                          "return_diagnostic": "live_registration_unverified_version", "private": "sensitive-test"}), \
             patch("src.runtime.wake_worker.resume") as worker, patch.object(main, "_register_caller") as register:
            result = self.ai("--check")
        self.assertEqual(result["model_calls"], 0)
        self.assertEqual(result["receiver_check"]["stage"], "compatibility")
        self.assertEqual(result["receiver_check"]["observations"]["host_process"], "seen_by_receiver")
        self.assertNotIn("sensitive-test", str(result))
        worker.assert_not_called()
        register.assert_not_called()

    def test_opaque_unknown_and_absent_receiver_have_distinct_safe_guidance(self):
        local = guide.feedback("fixture", "chat", "message", "secret-expected", ["secret-actual"], "host_contract_changed")
        self.assertEqual(local["drift_diff"], {"expected": "unreported", "observed": "unreported"})
        for raw in ("secret-should-not-return", ["bad"], None):
            result = guide.basic_check("fixture", "chat", {"reason": raw, "host_version": raw})
            self.assertEqual(result["observation"], "unknown")
            self.assertNotIn("secret-should-not-return", str(result))
            self.assertEqual(result["observations"]["host_version"], "unobserved")
        notice = guide.sender_feedback({"reason": "receiver_not_registered", "can_retry_after_check": True},
                                       "fixture", "chat", "message")
        self.assertEqual(notice["receiver_check"]["observation"], "unavailable")
        self.assertNotIn("drift_diff", notice)
        self.assertNotIn("receiver_cli_args", guide.sender_feedback(
            {"reason": "unclassified_receiver", "can_retry_after_check": True}, "fixture", "chat", "message"))

    def test_official_queue_check_is_scoped_to_mode_and_profile(self):
        with patch.dict(main.os.environ, {"XDEV_CLAUDE_HOME": "", "CLAUDE_CONFIG_DIR": ""}), \
             patch("src.adapters.official_channel.inspect_registered", return_value=True) as registered:
            self.assertNotIn("placement", self.ai("--check")["receiver_check"])
            registered.assert_not_called()
            queued = self.ai("--check", "--queue")
            alias = main._parse_and_run(self.root, ["ai", "--check", "--client", "claude-channel", "--session", CHAT])
        self.assertEqual(queued["status"], "unconfirmed")
        self.assertEqual(queued["receiver_check"]["queue_registration"], "registered")
        self.assertEqual(queued["receiver_check"]["reason"], "receiver_root_unverified")
        self.assertNotIn("placement", queued["receiver_check"])
        self.assertEqual(alias["status"], "ready_to_attempt")
        self.assertEqual(alias["receiver_check"]["placement"], "queue")
        self.assertEqual(registered.call_count, 2)


if __name__ == "__main__":
    unittest.main()
