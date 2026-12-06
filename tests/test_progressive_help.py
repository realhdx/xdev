"""The CLI and MCP share optional guides and keep normal operations untouched."""

import contextlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.adapters import inprocess_cli
from src.cli import main


class ProgressiveHelpTests(unittest.TestCase):
    def test_cli_and_mcp_return_identical_bilingual_guides_without_creating_state(self):
        with tempfile.TemporaryDirectory() as base:
            root = Path(base) / "no-installation"
            for group in ("choose", "onboard"):
                for lang in ("en", "zh"):
                    output = io.StringIO()
                    with self.subTest(group=group, lang=lang), contextlib.redirect_stdout(output), \
                         patch.object(main, "_register_caller") as register:
                        self.assertEqual(main._parse_and_run(root, ["help", group, lang]), 0)
                        self.assertEqual(output.getvalue().strip(), inprocess_cli.help_text(group, lang))
                        register.assert_not_called()
            self.assertFalse(root.exists())

    def test_selection_and_workflows_cover_distinct_output_types(self):
        guide = inprocess_cli.help_text("choose")
        for group in ("file", "job", "exec", "msg", "surface", "ai"):
            self.assertIn(group, guide)
            self.assertTrue(inprocess_cli.help_text(group, "workflow"))
        self.assertIn("pixels", guide)
        self.assertIn("本机", inprocess_cli.help_text("choose", "zh"))
        self.assertIn("msg preflight", inprocess_cli.help_text("onboard"))
        self.assertIn("--session", inprocess_cli.help_text("msg", "send"))
        self.assertIn("ai --check", inprocess_cli.help_text("ai", "check"))
        for group, operation in (("choose", "reset"), ("msg", "--delete"), ("missing", "")):
            with self.assertRaises(inprocess_cli.CLIArgumentError):
                inprocess_cli.help_text(group, operation)


if __name__ == "__main__":
    unittest.main()
