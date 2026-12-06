import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.adapters import dsh_host_tool, inprocess_cli, recipes
from src.cli import main
from src.runtime import cli_result


class LocalRecipeHistoryCLI(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def local(self, *args):
        output = io.StringIO()
        with redirect_stdout(output):
            code = main._parse_and_run(self.root, ["recipe", *args])
        value = json.loads(output.getvalue())
        self.assertEqual(code, 0 if value["ok"] else 1)
        return value

    def test_inspect_retire_and_reopen_with_no_host_calls(self):
        client, scope, base, label = "claude", "local-default", "legacy-trace-v1", "official-channel-v1"
        with patch("src.adapters.sessions.notify", side_effect=AssertionError("unexpected delivery")), \
                patch("src.runtime.wake_worker.resume", side_effect=AssertionError("unexpected worker")):
            info = self.local("list", "--client", client)
            self.assertEqual(info["canonical"], base)
            self.assertFalse((self.root / "state").exists())
            recipes.record(self.root, client, "chat-a", scope=scope, baseline=base, observed=label,
                           message_id="first", accepted=True)
            self.assertTrue(self.local("retire", label, "--client", client)["ok"])
            self.assertIn(label, self.local("list", "--client", client)["retired"])
            self.assertTrue(self.local("reopen", label, "--client", client)["ok"])
            result = self.local("list", "--client", client)
            self.assertNotIn(label, result["retired"])
            self.assertEqual(result["canonical"], base)

    def test_history_management_is_scoped_to_the_local_cli(self):
        for args in (["list", "unintended", "--client", "claude"], ["reopen", "--client", "claude"],
                     ["list", "--client", "codex"]):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.local(*args)
        with cli_result.capture(), self.assertRaisesRegex(ValueError, "local CLI"):
            main._parse_and_run(self.root, ["recipe", "retire", "some-label", "--client", "claude"])
        self.assertTrue(inprocess_cli.invoke(["recipe", "list", "--client", "claude"], root=self.root)["ok"])
        self.assertTrue(inprocess_cli.invoke(["recipe", "scopes"], root=self.root)["ok"])
        self.assertFalse(inprocess_cli.invoke(["recipe", "reopen", "some-label", "--client", "claude"],
                                             root=self.root)["ok"])
        self.assertFalse((self.root / "state").exists())

    def test_native_dsh_inventory_is_read_only(self):
        session = "session-11111111-1111-4111-8111-111111111111"
        def call(action, args):
            return dsh_host_tool.dispatch({"session": session, "action": action, "arguments": args}, self.root)

        self.assertEqual(call("recipe-list", ["--client", "claude"])["canonical"], "legacy-trace-v1")
        self.assertEqual(call("recipe-scopes", [])["scopes"], [])
        self.assertIn("--client", inprocess_cli.help_text("msg", "recipe-list"))
        self.assertIn("--after-id", inprocess_cli.help_text("msg", "recipe-scopes"))
        with self.assertRaisesRegex(ValueError, "Invalid mailbox action"):
            call("recipe-retire", ["some-label", "--client", "claude"])
        self.assertFalse(call("recipe-list", ["retire", "--client", "claude"])["ok"])
        self.assertFalse((self.root / "state").exists())

    def test_find_and_release_one_scope_of_a_discontinued_client(self):
        for scope in ("one", "two"):
            recipes.record(self.root, "older-app", "chat", scope=scope, baseline="base", observed="alternate",
                           message_id="first-" + scope, accepted=True)
        listing = self.local("scopes", "--client", "older-app")
        self.assertEqual({row["scope"] for row in listing["scopes"]}, {"one", "two"})
        args = ["--client", "older-app", "--scope", "one"]
        self.assertFalse(self.local("release", "wrong", *args)["ok"])
        self.assertTrue(self.local("release", "base", *args)["ok"])
        after = self.local("scopes", "--client", "older-app")
        self.assertEqual([row["scope"] for row in after["scopes"]], ["two"])

    def test_help_reaches_the_cli_without_observing_or_modifying_receivers(self):
        self.assertIn("--client", inprocess_cli.help_text("recipe"))
        self.assertIn("recipe list", inprocess_cli.help_text("recipe", "workflow"))
        self.assertIn("reopen LABEL", inprocess_cli.help_text("recipe", "reopen"))
