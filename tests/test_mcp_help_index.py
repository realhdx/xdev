import asyncio
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import unittest


@unittest.skipUnless(importlib.util.find_spec("mcp"), "requires the optional official MCP SDK")
class MCPHelpIndexTests(unittest.TestCase):
    def test_new_client_can_find_on_demand_guides_and_runtime_from_the_usual_tools(self):
        from mcp import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client

        async def check(root, log):
            params = StdioServerParameters(command=sys.executable, args=["-B", "-m", "src.cli.main", "mcp"],
                cwd=Path(__file__).resolve().parents[1], env={"XDEV_HOME": str(root), "XDEV_DSH_SESSION_TOOL": "0"})
            async with stdio_client(params, errlog=log) as streams, ClientSession(*streams) as client:
                intro = (await client.initialize()).instructions
                self.assertIn("xdev_help('choose')", intro)
                self.assertIn("xdev_help('onboard')", intro)
                self.assertNotIn("dispatcher_source", intro)
                for group in ("choose", "onboard"):
                    guide = await client.call_tool("xdev_help", {"group": group})
                    self.assertFalse(guide.isError, guide)
                    self.assertTrue(any(block.text.strip() for block in guide.content if block.type == "text"))
                who = await client.call_tool("xdev_who", {"host": "local"})
                self.assertFalse(who.isError, who)
                self.assertIn("reload_required", who.structuredContent["_mcp_runtime"])
                for action, args in (("recipe-list", ["--client", "claude"]), ("recipe-scopes", [])):
                    result = await client.call_tool("xdev_msg", {"action": action, "arguments": args})
                    self.assertFalse(result.isError, result)
                    self.assertTrue(result.structuredContent["ok"])
                denied = await client.call_tool("xdev_msg", {"action": "recipe-reopen",
                                                "arguments": ["example", "--client", "claude"]})
                self.assertTrue(denied.isError)
                self.assertFalse((root / "state" / "adapter-recipes.sqlite3").exists())

        with tempfile.TemporaryDirectory() as directory, open(os.devnull, "w") as log:
            root = Path(directory)
            (root / "config.json").write_text('{"device": "fixture"}', encoding="utf-8")
            asyncio.run(check(root, log))
