"""Exercise mail tool argument boundaries without opening a body file or delivering mail."""

import argparse
import asyncio
import io
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from src.adapters import dsh_host_tool, inprocess_cli, mcp_stdio, official_channel
from src.cli import letters, main


def option_help(parser, action, option):
    """The help string of one option of msg ACTION, read from the parser that renders it."""
    for name in ("msg", action):
        parser = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction)).choices[name]
    return next(a.help for a in parser._actions if option in a.option_strings)


class MailBodyScope(unittest.TestCase):
    def setUp(self):
        self.root = Path("fixture-root")
        self.session = "00000000-0000-4000-8000-000000000001"
        # Supply parser product metadata and caller bindings from memory.
        self.enterContext(patch.object(Path, "read_text", return_value=json.dumps(
            {"product": "xdev", "series": "windows-pair", "version": "fixture"})))
        self.runtime = {"pinned_release": "fixture-pinned", "active_release": "fixture-active",
                        "reload_required": True}
        self.enterContext(patch.object(inprocess_cli, "runtime_metadata", return_value=self.runtime))
        self.enterContext(patch.object(inprocess_cli.transport, "home", return_value=self.root))
        self.channel = SimpleNamespace(client="claude", root=self.root, binding=lambda: {"session": self.session})
        self.dispatch = self.enterContext(patch.object(main, "_parse_and_run", side_effect=self.parse))

    @staticmethod
    def parse(root, argv, *, parser):
        parsed = parser.parse_args(argv)
        return {"ok": True, "body": parsed.text, "return_session": parsed.return_session}

    def call(self, client, action, args):
        if client == "mcp":
            return mcp_stdio._invoke(inprocess_cli.mailbox_argv(action, args), 1)
        if client == "dsh":
            return dsh_host_tool.dispatch({"action": action, "arguments": args, "session": "session-" + self.session},
                                          self.root)
        return asyncio.run(official_channel.Channel.tool(self.channel, "xdev_channel_msg",
                                                        {"action": action, "arguments": args}))

    def test_tools_reject_external_input_before_mail_dispatch(self):
        label = "fixture-input-name"
        self.enterContext(patch.object(main, "read_body_file", side_effect=AssertionError("Unexpected file input")))
        self.enterContext(patch.object(letters, "read_body_file", side_effect=AssertionError("Unexpected file input")))
        for client in ("mcp", "dsh", "channels"):
            for action in ("send", "forward", "reply"):
                initial = [] if action == "send" else ["original-fixture-id"]
                for source in (["--text-file", label], ["--text-file=" + label], ["--stdin"]):
                    with self.subTest(client=client, action=action, option=source[0]):
                        result = self.call(client, action, initial + source)
                        self.assertEqual(result["error_code"], "CLI_ARGUMENT_ERROR")
                        self.assertEqual(result["_mcp_runtime"], self.runtime)
                        self.assertIn(source[0].split("=")[0], result["error_message"])
                        self.assertIn("--text", result["error_message"])
                        self.assertNotIn(label, json.dumps(result))
                        self.dispatch.assert_not_called()

    def test_inline_multiline_argument_remains_literal_in_each_tool(self):
        body = "--text-file=literal text\n\n第二段。\n"
        for client in ("mcp", "dsh", "channels"):
            for action in ("send", "forward", "reply"):
                initial = [] if action == "send" else ["original-fixture-id"]
                with self.subTest(client=client, action=action):
                    result = self.call(client, action, initial + ["--text=" + body])
                    self.assertTrue(result["ok"], result)
                    self.assertEqual(result["body"], body)
        self.assertEqual(self.dispatch.call_count, 9)

    def test_missing_original_id_and_text_value_are_distinguished(self):
        for client in ("mcp", "dsh", "channels"):
            for action, args, expected in (
                ("reply", ["--text", "synthetic body"], "original message ID"),
                ("forward", ["--text", "synthetic body"], "original message ID"),
                ("reply", ["original-fixture-id"], "reply body"),
                ("send", ["--text"], "--text requires a value"),
                ("send", ["--to"], "--to requires a value"),
                ("send", ["--also", "one"], "--also requires 3 values"),
                ("send", ["--steer", "--queue"], "Choose only one"),
            ):
                with self.subTest(client=client, action=action, expected=expected):
                    result = self.call(client, action, args)
                    self.assertEqual(result["error_code"], "CLI_ARGUMENT_ERROR")
                    self.assertEqual(result["_mcp_runtime"], self.runtime)
                    self.assertIn(expected, result["error_message"])
                    self.assertNotIn("synthetic body", json.dumps(result))
        self.dispatch.assert_not_called()

    def test_choices_and_unknown_arguments_do_not_echo_values(self):
        private_value = "fixture-private/unsent material"
        for client in ("mcp", "dsh", "channels"):
            for action, args, expected in (
                ("send", ["--intent", private_value], ["--intent", "inform", "request_reply"]),
                ("send", ["--wait-reply", private_value], ["--wait-reply"]),
                ("reply", ["fixture-id", "--text=ok", "--audience", private_value],
                 ["--audience", "callback", "original-author"]),
                ("send", ["--text", private_value, "--unknown-fixture=" + private_value], ["action's help"]),
                ("send", ["--text", "--text-file=literal text", "--intent", private_value], ["--intent", "inform"]),
                ("send", ["--subject", "--text-file=literal subject", "--intent", private_value], ["--intent", "inform"]),
                ("forward", ["fixture-id", "--text-file=" + private_value], ["--text-file", "--text"]),
                ("forward", ["--text-file=" + private_value], ["--text-file", "--text"]),
                ("reply", ["--text-file=" + private_value, "--text=ok"], ["--text-file", "--text"]),
            ):
                with self.subTest(client=client, action=action, expected=expected):
                    result = self.call(client, action, args)
                    self.assertEqual(result["error_code"], "CLI_ARGUMENT_ERROR")
                    self.assertEqual(result["_mcp_runtime"], self.runtime)
                    for hint in expected:
                        self.assertIn(hint, result["error_message"])
                    self.assertNotIn(private_value, json.dumps(result))
                    self.assertNotIn("--unknown-fixture", json.dumps(result))
        self.dispatch.assert_not_called()

    def test_option_like_inline_text_and_end_of_options_remain_literal(self):
        for client in ("mcp", "dsh", "channels"):
            for args, expected in (
                (["--text=--stdin"], "--stdin"),
                (["--text", "--text-file=literal text"], "--text-file=literal text"),
                (["--text", "a paragraph mentioning --stdin and --text-file"], "a paragraph mentioning --stdin and --text-file"),
            ):
                with self.subTest(client=client, args=args):
                    result = self.call(client, "send", args)
                    self.assertTrue(result["ok"], result)
                    self.assertEqual(result["body"], expected)
                    self.assertEqual(result["_mcp_runtime"], self.runtime)
        self.assertEqual(self.dispatch.call_count, 9)
        # Only the parser handles this synthetic positional ID, no mailbox lookup occurs.
        self.assertEqual(self.call("mcp", "reply", ["--text=hello", "--", "--stdin"])["body"], "hello")

    def test_bound_channel_keeps_automatic_and_explicit_return_address(self):
        self.assertEqual(self.call("channels", "send", ["--text", "hello"])["return_session"], self.session)
        self.assertEqual(self.call("channels", "send", ["--text", "hello", "--return-session", "fixture-callback"])
                         ["return_session"], "fixture-callback")
        self.assertIsNone(self.call("channels", "send", ["--text", "hello", "--one-way"])["return_session"])

    def test_original_argparse_owns_abbreviations_and_positional_delimiter(self):
        for client in ("mcp", "dsh", "channels"):
            with self.subTest(client=client):
                args = ["--st", "--tex", "--text-file=literal text"]
                self.assertEqual(self.call(client, "send", args)["body"], "--text-file=literal text")
                args = ["--text=body", "--", "--text-file=literal ID"]
                self.assertEqual(self.call(client, "reply", args)["body"], "body")
                for option in ("--stdin", "--text-file", "--text-file=fixture-private/path"):
                    result = self.call(client, "reply", [option])
                    self.assertEqual(result["error_code"], "CLI_ARGUMENT_ERROR")
                    self.assertIn(option.partition("=")[0], result["error_message"])
                    self.assertNotIn("fixture-private", str(result))
                    self.assertEqual(result["_mcp_runtime"], self.runtime)
        self.assertEqual(self.dispatch.call_count, 6)

    def test_help_matches_each_caller_and_cli_input_stays_available(self):
        cli = main._parser(parser_class=inprocess_cli.QuietArgumentParser)
        tool = main._parser(parser_class=inprocess_cli.QuietArgumentParser, local_mail_input=False)
        for action in ("send", "forward", "reply"):
            initial = ["msg", action] + ([] if action == "send" else ["original-fixture-id"])
            self.assertEqual(cli.parse_args(initial + ["--text-file", "fixture-name"]).text_file, Path("fixture-name"))
            # A shell caller of --text is pointed to --text-file; the tool help keeps naming only --text.
            self.assertIn("--text-file", option_help(cli, action, "--text"))
            self.assertNotIn("--text-file", option_help(tool, action, "--text"))
            self.assertIn("--text-file", inprocess_cli.help_text("msg", action, local_mail_input=True))
            tool_help = inprocess_cli.help_text("msg", action)
            self.assertIn("--text", tool_help)
            self.assertNotIn("--text-file", tool_help)
            self.assertNotIn("--stdin", tool_help)
            for client in ("mcp", "dsh", "channels"):
                self.assertEqual(self.call(client, action, ["--help"])["help"], tool_help)
            if action != "reply":
                self.assertTrue(cli.parse_args(initial + ["--stdin"]).stdin)

    def test_forward_default_comment_and_inline_send_requirement(self):
        self.assertIsNone(self.call("mcp", "forward", ["original-fixture-id"])["body"])
        self.assertIsNone(self.call("mcp", "send", ["--forward-of", "original-fixture-id"])["body"])
        missing = self.call("mcp", "send", [])
        self.assertEqual(missing["error_code"], "CLI_ARGUMENT_ERROR")
        self.assertNotIn("--text-file", missing["error_message"])
        self.assertEqual(self.dispatch.call_count, 2)

    def test_local_reader_uses_utf8_and_preserves_requested_reply_line_endings(self):
        opened = Mock()
        opened.open.return_value = io.StringIO("一\r\n\r\n二\r\n", newline="")
        # The ordinary local CLI delegates all three mail operations to this reader.
        self.assertEqual(letters.read_body_file(opened, newline=""), "一\r\n\r\n二\r\n")
        opened.open.assert_called_once_with(encoding="utf-8-sig", newline="")
