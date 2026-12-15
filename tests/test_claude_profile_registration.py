"""SessionStart profile associations, using temporary records and simulated host evidence only."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.adapters import claude, claude_profile, inprocess_cli, official_channel
from src.runtime import messages


CHAT = "00000000-0000-4000-8000-000000000011"
OTHER = "00000000-0000-4000-8000-000000000012"


class ProfileRegistrationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.profile = self.root / "fixture-profile"
        self.bindings = self.root / "state/official-channels/claude/bindings"
        self.bindings.mkdir(parents=True)
        self.store = self.bindings / "profiles.sqlite3"
        self.host = {"engine_pid": 1111, "engine_start": "70000001"}
        self.process = {"image": r"C:\fixture\claude.exe", "start": "70000001", "pid_domain": "win32:fixture",
                        "same_user": True}
        self.own = self.enterContext(patch.object(official_channel, "_own_host", return_value=self.host))
        self.live = self.enterContext(patch.object(official_channel, "_process", return_value=self.process))
        self.enterContext(patch.object(claude, "_process", return_value=self.process))
        self.binding = self.enterContext(patch.object(official_channel, "current_binding", return_value={"session": CHAT}))
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("XDEV_CLAUDE_HOME", None)
        self.opt(True)
        self.configure(self.profile)

    def opt(self, enabled):
        (self.root / "config.json").write_text(json.dumps({"device": "station", "peers": {"other": {"ssh": "peer"}},
                                                           "claude_profile_registration": enabled}))

    def configure(self, profile):
        os.environ["CLAUDE_CONFIG_DIR"] = str(profile)
        (profile / "sessions").mkdir(parents=True, exist_ok=True)
        self.meta = profile / "sessions/1111.json"
        self.native = {"pid": 1111, "sessionId": CHAT, "procStartFt": "70000001", "pidDomain": "win32:fixture",
                       "peerProtocol": 1, "version": "2.1.331"}
        self.meta.write_text(json.dumps(self.native))
        self.payload = {"hook_event_name": "SessionStart", "session_id": CHAT,
                        "transcript_path": str(profile / "projects" / "some-project" / (CHAT + ".jsonl"))}

    def register(self):
        return claude_profile.register_from_hook(self.root, self.payload)

    def test_proof_reused_in_both_processes_as_presence_only(self):
        self.assertTrue(self.register())
        os.environ.pop("CLAUDE_CONFIG_DIR")
        self.assertEqual(claude_profile.lookup(self.root, CHAT)["home"], self.profile)
        with patch.object(Path, "glob", side_effect=AssertionError("no directory discovery")):
            views = [claude.effective_root(CHAT, in_delivery_process=delivery, xdev_root=self.root)
                     for delivery in (False, True)]
        self.assertEqual(views[0], views[1])
        self.assertEqual(views[0]["reason"], "profile_seen_use_official_channel")
        self.assertIsNone(views[0]["registration"])
        readiness = [claude.route_readiness(self.root, CHAT, in_delivery_process=delivery) for delivery in (False, True)]
        self.assertEqual(readiness[0], readiness[1])
        self.assertEqual(readiness[0]["status"], "requires_receiver_binding")
        self.assertNotIn(str(self.profile), json.dumps(readiness))
        checked = inprocess_cli.invoke(["ai", "--check", "--client", "claude", "--session", CHAT], root=self.root)
        self.assertTrue(checked["ok"], checked)
        self.assertEqual(checked["status"], "unsupported")
        self.assertEqual(checked["receiver_check"]["observations"]["registration"], "live_record")
        self.assertNotIn(str(self.profile), json.dumps(checked))
        with patch.object(claude, "registered_channel", return_value=True):
            queued = inprocess_cli.invoke(["ai", "--check", "--client", "claude", "--session", CHAT, "--queue"],
                                          root=self.root)
        self.assertEqual(queued["status"], "ready_to_attempt")
        self.assertNotIn(str(self.profile), json.dumps(queued))
        self.assertIsNone(claude_profile.lookup(self.root, OTHER))
        self.opt(False)
        self.assertIsNone(claude_profile.lookup(self.root, CHAT))

    def test_matching_delivery_environment_can_use_only_the_verified_public_channel(self):
        self.assertTrue(self.register())
        endpoint = {"device":"station","client":"claude","session":CHAT,"delivery":"queue"}
        for key, value, expected in (
            ("CLAUDE_CONFIG_DIR", self.profile, True),
            ("XDEV_CLAUDE_HOME", self.profile, True),
            ("XDEV_CLAUDE_HOME", self.root / "another-slot", False),
            ("CLAUDE_CONFIG_DIR", self.root / "another-slot", False),
        ):
            identifier = f"queue-env-{key}-{expected}"
            messages.handle(self.root, "deliver", {"id":identifier,"from":"other","to":"station",
                            "recipient_endpoint":endpoint,"envelope_version":2,"text":"Fixture"})
            with (self.subTest(key=key, expected=expected), patch.dict(os.environ, {key:str(value)}),
                  patch.object(claude,"registered_channel",return_value=True),
                  patch.object(official_channel,"_submit_locked",return_value={"status":"channel_selected"}) as post,
                  patch.object(claude,"_scan",side_effect=AssertionError("verified profiles cannot select a private route")),
                  patch.object(claude,"_write_bounded",side_effect=AssertionError("no private writer"))):
                checked = inprocess_cli.invoke(["ai","--check","--client","claude","--session",CHAT,"--queue"], root=self.root)
                sent = claude.submit(self.root, identifier, CHAT, allow_registered_channel=True)
                if expected:
                    self.assertEqual(checked["status"], "ready_to_attempt", checked)
                    self.assertEqual(sent["status"], "channel_selected", sent)
                    post.assert_called_once()
                else:
                    self.assertNotEqual(checked["status"], "ready_to_attempt", checked)
                    self.assertNotEqual(sent["status"], "channel_selected", sent)
                    post.assert_not_called()

    def test_matched_legacy_version_cannot_supply_a_private_writer(self):
        self.native.update(version="2.1.325", peerProtocol=1)
        self.process["image"] = r"C:\fixture\claude-code\2.1.325\0123456789ab\claude.exe"
        self.meta.write_text(json.dumps(self.native))
        self.assertTrue(self.register())
        del os.environ["CLAUDE_CONFIG_DIR"]
        endpoint = {"device": "station", "client": "claude", "session": CHAT, "delivery": "queue"}
        messages.handle(self.root, "deliver", {"id": "profile-presence-only", "from": "other", "to": "station",
            "recipient_endpoint": endpoint, "recipient_identity": {k:v for k,v in endpoint.items() if k != "delivery"},
            "envelope_version": 2, "text": "Check the draft"})
        for name in ("_scan", "_select_home", "_trace_marker", "_write_bounded"):
            self.enterContext(patch.object(claude, name, side_effect=AssertionError("unexpected " + name)))
        reader = claude.effective_root(CHAT, in_delivery_process=True, xdev_root=self.root)
        self.assertIsNone(reader["home"])
        self.assertIsNone(reader["registration"])
        with patch.object(claude, "registered_channel", return_value=False):
            self.assertEqual(claude.route_readiness(self.root, CHAT, allow_queue=True)["status"], "requires_receiver_binding")
            result = claude.submit(self.root, "profile-presence-only", CHAT, allow_registered_channel=True)
            self.assertEqual(result["status"], "requires_receiver_binding", result)
            self.assertFalse(result["submitted"])
            self.assertIn("official Channels", result["next_action"])
            self.assertNotIn(str(self.profile), json.dumps(result))
        with (patch.object(claude, "registered_channel", return_value=True),
              patch.object(official_channel, "_submit_locked", return_value={"status": "channel_selected"}) as emit):
            self.assertEqual(claude.submit(self.root, "profile-presence-only", CHAT, allow_registered_channel=True)["status"],
                             "channel_selected")
            emit.assert_called_once()

    def test_registration_requires_opt_in_host_hook_native_record_and_exact_transcript(self):
        self.opt(False)
        self.assertFalse(self.register())
        self.opt(True)
        self.own.return_value = None
        self.assertFalse(self.register())
        self.own.return_value = self.host
        self.binding.return_value = {"session": OTHER}
        self.assertFalse(self.register())
        self.binding.return_value = {"session": CHAT}
        for key, bad in (("pid", 2111), ("sessionId", OTHER), ("procStartFt", "other"), ("pidDomain", "other")):
            with self.subTest(key=key):
                self.meta.write_text(json.dumps({**self.native, key: bad}))
                self.assertFalse(self.register())
        self.meta.write_text(json.dumps(self.native))
        self.payload["transcript_path"] = str(self.root / "copy" / "projects/proj" / (CHAT + ".jsonl"))
        self.assertFalse(self.register())
        self.assertFalse(self.store.exists())

    def test_family_scope_is_stable_private_and_distinct_for_two_profiles(self):
        self.assertTrue(self.register())
        first = claude_profile.lookup(self.root, CHAT)["scope"]
        self.assertRegex(first, r"^profile-[0-9a-f]{24}$")
        self.assertTrue(self.register())
        self.assertEqual(first, claude_profile.lookup(self.root, CHAT)["scope"])
        self.configure(self.root / "second-profile")
        self.binding.return_value = {"session": OTHER}
        self.payload["session_id"] = OTHER
        self.payload["transcript_path"] = str(self.root / "second-profile/projects/proj" / (OTHER + ".jsonl"))
        self.meta.write_text(json.dumps({**self.native, "sessionId": OTHER}))
        self.assertTrue(self.register())
        second = claude_profile.lookup(self.root, OTHER)["scope"]
        self.assertNotEqual(first, second)
        self.assertRegex(second, r"^profile-[0-9a-f]{24}$")

    def test_retired_official_channel_names_only_this_profiles_policy(self):
        self.assertTrue(self.register())
        profile = claude_profile.lookup(self.root, CHAT)
        policy = {"scope": profile["scope"], "channel": "retired", "legacy": "canonical"}
        with (patch.object(claude, "recipe_route_states", return_value=policy),
              patch.object(official_channel, "_submit_locked") as submit):
            checked = claude.route_readiness(self.root, CHAT, allow_queue=True)
            result = claude.submit(self.root, "retired-profile", CHAT, allow_registered_channel=True)
        self.assertEqual(checked["reason"], "profile_channel_retired")
        self.assertEqual(result["diagnostic_code"], checked["reason"])
        self.assertFalse(result["submitted"])
        self.assertNotIn("legacy_policy", result)
        submit.assert_not_called()

    def test_exit_pid_reuse_root_rotation_and_conflict(self):
        self.assertTrue(self.register())
        self.live.return_value = {**self.process, "start": "another-birth"}
        self.assertIsNone(claude_profile.lookup(self.root, CHAT))
        self.live.return_value = None
        self.assertIsNone(claude_profile.lookup(self.root, CHAT))
        self.live.return_value = self.process
        self.binding.side_effect = ValueError("ambiguous")
        self.assertEqual(claude_profile.lookup(self.root, CHAT), {"reason": "receiver_root_unverified"})
        self.binding.side_effect = None
        self.meta.write_text(json.dumps({**self.native, "sessionId": OTHER}))
        self.assertEqual(claude_profile.lookup(self.root, CHAT), {"reason": "receiver_root_unverified"})
        self.meta.write_text(json.dumps(self.native))
        self.configure(self.root / "another-profile")
        self.assertTrue(self.register())
        self.assertEqual(claude_profile.lookup(self.root, CHAT), {"reason": "ambiguous_live_registration"})

    def test_explicit_address_and_reserved_letter_keep_original_root(self):
        self.assertTrue(self.register())
        os.environ.pop("CLAUDE_CONFIG_DIR")
        pinned = str(self.root / "original")
        with patch.object(claude_profile, "lookup", side_effect=AssertionError("must not consult a new registration")):
            saved = claude.effective_root(CHAT, in_delivery_process=True, pinned_home=pinned, xdev_root=self.root)
            self.assertEqual(saved["home"], Path(pinned))
            with patch.object(claude, "_select_home", return_value=(Path(pinned), None, "no_live_registration", 0)):
                explicit = claude.effective_root(CHAT, pinned, in_delivery_process=True, xdev_root=self.root)
            self.assertEqual(explicit["source"], "address")

    def test_conflicting_process_override_and_missing_metadata_never_grant_readiness(self):
        self.assertTrue(self.register())
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.root / "different")
        view = claude.effective_root(CHAT, in_delivery_process=True, xdev_root=self.root)
        self.assertEqual(view["reason"], "receiver_root_unverified")
        self.assertIsNone(view["registration"])
        self.meta.unlink()
        self.assertEqual(claude_profile.lookup(self.root, CHAT), {"reason": "receiver_root_unverified"})
