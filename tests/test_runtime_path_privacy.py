"""Runtime and native receipts may identify a release or letter without exposing host paths."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.adapters import inprocess_cli
from src.cli import main
from src.runtime import session_relay, transport


class RuntimePathPrivacyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "private-install-root"
        self.root.mkdir()
        (self.root / "config.json").write_text(json.dumps({"device": "here", "peers": {"peer": {}}}),
                                               encoding="utf-8")
        self.enterContext(patch.object(transport, "home", return_value=self.root))
        self.profile = str(self.root / "private-chat-profile")

    def test_who_and_tool_errors_keep_release_pins_without_source_or_install_paths(self):
        pinned, active = "a" * 64, "b" * 64
        module = self.root / "releases" / pinned / "src" / "adapters" / "inprocess_cli.py"
        (self.root / "current.txt").write_text(active + "\n" + pinned + "\n", encoding="ascii")
        with patch.object(inprocess_cli, "__file__", str(module)), patch.object(main, "_actor", return_value=(None, None)):
            who = inprocess_cli.invoke(["who"], root=self.root)
            failure = inprocess_cli.invoke(["msg", "reply"], root=self.root)
        self.assertTrue(who["ok"], who)
        self.assertEqual(who["device"], "here")
        self.assertNotIn("home", who)
        self.assertFalse(failure["ok"], failure)
        for result in (who, failure):
            metadata = result["_mcp_runtime"]
            self.assertEqual((metadata["pinned_release"], metadata["active_release"], metadata["reload_required"]),
                             (pinned, active, True))
            self.assertNotIn("source_root", metadata)
            self.assertNotIn("dispatcher_source", metadata)
            self.assertNotIn("private-install-root", json.dumps(result))

    def test_older_peer_paths_filtered_from_who_and_notification_but_preserved_in_explicit_address(self):
        previous = {"ok": True, "device": "peer", "home": self.profile}
        receipt = {"ok": True, "status": "already_admitted", "claude_home": self.profile,
                   "evidence": "original_trace_user_marker", "notice_id": "notice"}
        envelope = {"ok": True, "message": {"recipient_endpoint": {"claude_home": self.profile}}}
        with patch.object(transport, "peer_request", side_effect=[previous, receipt, envelope]) as rpc:
            self.assertNotIn("home", main._call(self.root, "peer", "system", "who", {}))
            note = main._call(self.root, "peer", "ai", "notify", {"claude_home": self.profile}, direct=True)
            self.assertEqual(note, {"ok": True, "status": "already_admitted",
                                    "evidence": "original_trace_user_marker", "notice_id": "notice"})
            self.assertEqual(rpc.call_args.args[1]["payload"]["claude_home"], self.profile)
            self.assertTrue(rpc.call_args.kwargs["direct"])
            self.assertEqual(main._call(self.root, "peer", "msg", "wait", {"id": "letter"}), envelope)
        self.assertEqual(receipt["claude_home"], self.profile)

    def test_local_rpc_and_ai_command_omit_private_receipt_fields(self):
        receipt = {"ok": True, "status": "already_queued", "client": "codex", "queue_id": "item",
                   "codex_home": self.profile, "cli_path": str(self.root / "private-cli.exe")}
        chat = "11111111-1111-4111-8111-111111111111"
        with patch.object(session_relay, "notify_local", return_value=receipt), \
                patch.object(session_relay, "_schedule_recovery", return_value={"status": "no_work"}):
            rpc = main._request(self.root, "ai", "notify", {"client": "codex", "session": chat, "id": "letter"})
            cli = inprocess_cli.invoke(["ai", "--client", "codex", "--session", chat, "--queue", "letter"],
                                       root=self.root)
        for result in (rpc, cli):
            self.assertEqual(result["queue_id"], "item", result)
            self.assertNotIn("codex_home", result)
            self.assertNotIn("cli_path", result)
        self.assertIn("codex_home", receipt)


if __name__ == "__main__":
    unittest.main()
