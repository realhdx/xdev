"""A stale connection can report its release without changing it or disclosing host paths."""

import asyncio
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

from src.adapters import inprocess_cli, mcp_stdio
from src.runtime import transport


class MCPRuntimeDriftTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "private-machine"
        self.root.mkdir()
        (self.root / "config.json").write_text('{"device":"station"}', encoding="utf-8")
        self.enterContext(patch.object(transport, "home", return_value=self.root))
        self.pinned, self.active = "a" * 64, "b" * 64

    def use_release(self, pinned):
        source = self.root / "releases" / pinned if pinned else self.root / "worktree"
        return patch.object(inprocess_cli, "__file__", str(source / "src" / "adapters" / "inprocess_cli.py"))

    def test_known_drift_preserves_the_argument_error_and_provides_safe_recovery(self):
        (self.root / "current.txt").write_text(self.active + "\n" + self.pinned + "\n", encoding="ascii")
        with self.use_release(self.pinned):
            bad = inprocess_cli.invoke(["msg", "reply", "private-letter", "--text-file=private-input"], root=self.root)
            good = inprocess_cli.invoke(["who"], root=self.root)
            help_result = inprocess_cli.invoke(["msg", "reply", "--help"], root=self.root)
            unknown_device = inprocess_cli.invoke(["who", "--host", "private-unpaired-device"], root=self.root)
        for result in (good, bad, help_result, unknown_device):
            self.assertIs(result["reload_required"], True)
            detail = result["_mcp_runtime"]
            self.assertEqual((detail["pinned_release"], detail["active_release"], detail["reload_required"]),
                             (self.pinned, self.active, True))
            self.assertNotIn("private-", json.dumps(result))
        for result in (bad, unknown_device):
            self.assertEqual(result["error_code"], "CLI_ARGUMENT_ERROR")
            for action in ("Reconnect xdev", "xdev_who", "status", "<original-letter-id>"):
                self.assertIn(action, result["reload_hint"])
        self.assertIn("--text", bad["error_message"])
        for result in (good, help_result):
            self.assertTrue(result["ok"])
            self.assertNotIn("reload_hint", result)

    def test_matching_or_unverifiable_pins_do_not_claim_drift(self):
        for loaded, pointer, expected in (
            (self.pinned, self.pinned, self.pinned), (None, self.active, self.active),
            (self.pinned, None, None), (self.pinned, "/private-invalid-pointer", None)
        ):
            with self.subTest(loaded=loaded, pointer=pointer), self.use_release(loaded):
                state = self.root / "current.txt"
                if pointer is None:
                    state.unlink(missing_ok=True)
                else:
                    state.write_text(pointer + "\n", encoding="ascii")
                bad = inprocess_cli.invoke(["unsupported-private-argument"], root=self.root)
                self.assertIs(bad["reload_required"], False)
                self.assertIs(bad["_mcp_runtime"]["reload_required"], False)
                self.assertEqual(bad["_mcp_runtime"]["active_release"], expected)
                self.assertNotIn("reload_hint", bad)
                self.assertNotIn("private-", json.dumps(bad))

    def test_worker_timeout_and_exception_keep_summary_without_argument_retry_hint(self):
        (self.root / "current.txt").write_text(self.active + "\n", encoding="ascii")
        for error in (TimeoutError(), RuntimeError("private-worker-detail")):
            with self.subTest(error=type(error)), self.use_release(self.pinned), \
                    patch.object(mcp_stdio, "_invoke", side_effect=error):
                result = asyncio.run(mcp_stdio._dispatch(["who"], 10))
                self.assertIs(result["reload_required"], True)
                self.assertEqual(result["_mcp_runtime"]["pinned_release"], self.pinned)
                self.assertNotIn("reload_hint", result)
                self.assertNotIn("private-", json.dumps(result))
                if isinstance(error, TimeoutError):
                    self.assertEqual(result["outcome"], "unknown")
                    self.assertEqual(result["error_code"], "MCP_OPERATION_TIMEOUT")

    @unittest.skipUnless(importlib.util.find_spec("mcp"), "requires the official MCP SDK")
    def test_stdio_connection_stays_pinned_until_its_next_launch(self):
        from deploy.deploy import LAUNCHER
        from mcp import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client

        source = Path(__file__).resolve().parents[1] / "src"
        for release in (self.pinned, self.active):
            shutil.copytree(source, self.root / "releases" / release / "src", ignore=shutil.ignore_patterns("__pycache__"))
        launcher = self.root / "launch.py"
        launcher.write_text(LAUNCHER, encoding="utf-8")
        pointer = self.root / "current.txt"
        pointer.write_text(self.pinned + "\n", encoding="ascii")
        params = StdioServerParameters(command=sys.executable, args=["-B", str(launcher), "mcp"],
                                       cwd=self.root, env={"XDEV_DSH_SESSION_TOOL": "0"})

        async def check(log):
            async with stdio_client(params, errlog=log) as streams, ClientSession(*streams) as client:
                await client.initialize()
                who = await client.call_tool("xdev_who", {})
                self.assertFalse(who.structuredContent["reload_required"])
                pointer.write_text(self.active + "\n", encoding="ascii")
                bad = await client.call_tool("xdev_msg", {"action": "reply", "arguments": []})
                self.assertTrue(bad.isError)
                self.assertTrue(bad.structuredContent["reload_required"])
                self.assertEqual(bad.structuredContent["_mcp_runtime"]["pinned_release"], self.pinned)
                self.assertIn("xdev_who", bad.structuredContent["reload_hint"])
            async with stdio_client(params, errlog=log) as streams, ClientSession(*streams) as client:
                await client.initialize()
                who = await client.call_tool("xdev_who", {})
                self.assertFalse(who.structuredContent["reload_required"])
                self.assertEqual(who.structuredContent["_mcp_runtime"]["pinned_release"], self.active)

        with open(os.devnull, "w") as log:
            asyncio.run(check(log))


if __name__ == "__main__":
    unittest.main()
