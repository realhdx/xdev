"""CLI address suggestions, verified host identity and bounded device reminders."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from src.adapters import caller_context, inprocess_cli
from src.cli import main, passive_check
from src.runtime import messages


CHAT = "22222222-2222-4222-8222-222222222222"
OTHER = "33333333-3333-4333-8333-333333333333"
CHAT_KEYS = ("CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_CHILD_SESSION", "CLAUDE_CODE_ENTRYPOINT", "CODEX_THREAD_ID")


class AddressHintTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "config.json").write_text(json.dumps({"device": "alpha"}), encoding="utf-8")
        self.claude = {"CLAUDE_CODE_SESSION_ID": CHAT, "CLAUDE_CODE_ENTRYPOINT": "cli"}

    def cli(self, hints, *args):
        env = {key: value for key, value in os.environ.items() if key not in CHAT_KEYS}
        env.update(hints, XDEV_HOME=str(self.root), PYTHONIOENCODING="utf-8")
        cmd = [sys.executable, "-B", "-m", "src.cli.main", *args]
        ran = subprocess.run(cmd, cwd=Path(__file__).resolve().parents[1], env=env,
                             encoding="utf-8", capture_output=True, timeout=20)
        self.assertTrue(ran.stdout.strip(), ran.stderr)
        return json.loads(ran.stdout)

    def stored(self, identifier):
        return messages.handle(self.root, "wait", {"id": identifier, "timeout": 0})["message"]

    def test_standalone_claude_and_codex_only_offer_local_arguments(self):
        for client, env in (("claude", self.claude), ("codex", {"CODEX_THREAD_ID": CHAT})):
            with self.subTest(client=client):
                found = self.cli(env, "msg", "whoami")
                self.assertEqual((found["status"], found["sender_endpoint"]), ("device_only", None))
                self.assertEqual(found["address_hint"], {"source": "cli_env", "status": "suggested", "verified": False,
                                 "client": client, "session": CHAT, "from_args": ["--from-client", client, "--from-session", CHAT]})
                self.assertNotIn("unread", json.dumps(found))
                self.assertNotIn("receiver_check", self.cli(env, "who"))

    def test_child_incomplete_invalid_and_ambiguous_environments(self):
        for env in ({"CLAUDE_CODE_SESSION_ID": CHAT}, {**self.claude, "CLAUDE_CODE_CHILD_SESSION": "1"},
                    {**self.claude, "CLAUDE_CODE_SESSION_ID": "invalid"}, {"CODEX_THREAD_ID": "invalid"}):
            with self.subTest(env=env):
                self.assertNotIn("address_hint", self.cli(env, "msg", "whoami"))
        for extra in (self.claude, {"CLAUDE_CODE_SESSION_ID": CHAT}):
            result = self.cli({**extra, "CODEX_THREAD_ID": OTHER}, "msg", "whoami")
            self.assertEqual(result["address_hint"], {"source": "cli_env", "status": "ambiguous", "verified": False})
            self.assertIsNone(result["sender_endpoint"])

    def test_cli_environment_cannot_register_or_consume_an_addressed_letter(self):
        env = {"CODEX_THREAD_ID": CHAT}
        author = {"device": "alpha", "client": "editor", "session": "reviewer"}
        target = {"device": "alpha", "client": "codex", "session": CHAT}
        messages.handle(self.root, "deliver", {"id": "addressed", "from": "alpha", "to": "alpha", "subject": "Review",
                        "envelope_version": 2, "sender_endpoint": author, "recipient_identity": target,
                        "recipient_endpoint": target, "reply_endpoint": author, "text": "scoped letter body"})
        registered = self.cli(env, "ai", "--register", "--client", "codex", "--session", CHAT)
        self.assertEqual(registered["error_code"], "CODEX_CALLER_UNIDENTIFIED")
        self.assertFalse((self.root / "state/codex-receivers.sqlite3").exists())
        for argv, code in ((("read", "addressed"), "READER_SESSION_REQUIRED"), (("inbox",), "INBOX_SCOPE_REQUIRED"),
                          (("wait", "--id", "addressed", "--timeout", "0"), "INBOX_SCOPE_REQUIRED")):
            result = self.cli(env, "msg", *argv)
            self.assertEqual(result.get("error_code"), code, result)
            self.assertNotIn("scoped letter body", json.dumps(result))
        reply = self.cli(env, "msg", "reply", "addressed", "--id", "attempt", "--text", "response")
        self.assertFalse(reply["ok"])
        self.assertIsNone(self.stored("attempt"))
        self.assertIsNone(self.stored("addressed")["read_at"])
        explicit = self.cli(env, "msg", "read", "addressed", "--as-client", "codex", "--as-session", CHAT)
        self.assertEqual(explicit["message"]["text"], "scoped letter body")

    def test_hints_stay_off_wire_and_manually_selected_address_wins(self):
        common = ["msg", "send", "--to", "alpha", "--text", "draft"]
        ordinary = self.cli(self.claude, *common, "--id", "device-letter")
        self.assertTrue(ordinary["ok"], ordinary)
        self.assertEqual(ordinary["address_hint"]["session"], CHAT)
        stored = self.stored("device-letter")
        self.assertIsNone(stored["sender_endpoint"])
        self.assertNotIn("cli_env", json.dumps(stored))
        self.assertNotIn(CHAT, json.dumps(stored))
        sent = self.cli(self.claude, *common, "--id", "my-letter", "--from-client", "editor", "--from-session", "mine")
        self.assertTrue(sent["ok"], sent)
        self.assertEqual(sent["address_hint"]["status"], "explicit_address_used")
        stored = self.stored("my-letter")
        self.assertEqual(stored["sender_identity_source"], "explicit")
        self.assertEqual(stored["sender_endpoint"]["session"], "mine")
        self.assertNotIn("cli_env", json.dumps(stored))
        self.assertNotIn(CHAT, json.dumps(stored))

    def test_shared_mcp_never_inherits_env_with_or_without_host_metadata(self):
        with patch.dict(os.environ, {**self.claude, "CODEX_THREAD_ID": OTHER}):
            unbound = inprocess_cli.invoke(["msg", "whoami"], root=self.root)
            self.assertEqual(unbound["status"], "device_only")
            self.assertNotIn("address_hint", unbound)
            with caller_context.bind({"threadId": CHAT}), patch.object(main.sessions, "readiness", return_value={"state": "ready"}):
                bound = inprocess_cli.invoke(["msg", "whoami"], root=self.root)
                self.assertEqual(bound["sender_identity_source"], "mcp_metadata")
                self.assertEqual(bound["sender_endpoint"]["session"], CHAT)
                self.assertNotIn("address_hint", bound)
                with patch("src.adapters.codex_receiver.register", return_value={"ok": True}) as register:
                    self.assertTrue(main._register_caller(self.root)["ok"])
                    register.assert_called_once_with(self.root, CHAT)

    def test_who_reports_only_confirmed_problem_once_and_keeps_explicit_check(self):
        session = "session-" + CHAT
        with caller_context.bind_dsh(session), patch.object(main.sessions, "readiness", return_value={
                "state": "not_ready", "status": "requires_activation", "reason": "session_offline"}) as probe:
            first = inprocess_cli.invoke(["who"], root=self.root)
            self.assertEqual(first["receiver_check"], {"side": "local", "stage": "registration", "observation": "unavailable",
                                                       "check_args": ["ai", "--check", "--client", "dsh", "--session", session]})
            self.assertNotIn("receiver_check", inprocess_cli.invoke(["who"], root=self.root))
            self.assertEqual(probe.call_count, 1)
            check = inprocess_cli.invoke(first["receiver_check"]["check_args"], root=self.root)
            self.assertEqual(check["status"], "unavailable")
            self.assertEqual(probe.call_count, 2)
        with caller_context.bind_dsh("session-" + OTHER), patch.object(main.sessions, "readiness", side_effect=OSError("private")):
            unknown = inprocess_cli.invoke(["who"], root=self.root)
            self.assertNotIn("receiver_check", unknown)
            self.assertNotIn("private", json.dumps(unknown))

    def test_slow_passive_probe_is_bounded_coalesced_and_keeps_exact_context(self):
        endpoint = {"device": "alpha", "client": "codex", "session": CHAT}
        started, finish, done = threading.Event(), threading.Event(), threading.Event()
        calls = []
        def slow(root, address):
            calls.append((caller_context.current()["session"], address))
            started.set()
            finish.wait(5)
            done.set()
            return {"return_session_status": "receiver_registered"}
        with caller_context.bind({"threadId": CHAT}), patch.object(passive_check, "_BUDGET", 0.02):
            try:
                before = time.monotonic()
                self.assertEqual(passive_check.inspect(self.root, endpoint, slow)["return_session_status"], "address_only")
                self.assertTrue(started.wait(0.5))
                self.assertNotIn("receiver_check", passive_check.inspect(self.root, endpoint, slow))
                self.assertLess(time.monotonic() - before, 0.8)
                self.assertEqual(calls, [(CHAT, endpoint)])
            finally:
                finish.set()
            self.assertTrue(done.wait(1))
            self.assertEqual(passive_check.inspect(self.root, endpoint, slow)["return_session_status"], "receiver_registered")
            self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
