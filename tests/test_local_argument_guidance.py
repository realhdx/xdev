"""A failing local validation may select a fixed example; a remote receipt cannot supply it."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from src.adapters import caller_context, inprocess_cli
from src.cli import main
from src.runtime import cli_result, diagnostics, transport


CHAT = "11111111-1111-4111-8111-111111111111"
PRIVATE = r"C:\private-machine\private-input"


class LocalArgumentGuidanceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "config.json").write_text('{"device":"station","peers":{"peer":{}}}', encoding="utf-8")
        self.enterContext(caller_context.bind(None))
        self.enterContext(patch.object(transport, "home", return_value=self.root))

    def send(self, *more, client="codex"):
        return inprocess_cli.invoke(["msg","send","--to","station","--client",client,"--session",CHAT,
                                     "--text","fixture",*more], root=self.root)

    def test_missing_callback_uses_the_senders_actual_identity_evidence(self):
        unknown = self.send()
        self.assertEqual(unknown["error_code"], "RETURN_ENDPOINT_REQUIRED")
        self.assertIn("--from-session MY_CHAT", unknown["argument_example"])
        known = self.send("--from-client","other","--from-session","opaque")
        self.assertEqual(known["argument_example"], "--return-client MY_APP --return-session MY_CHAT")
        for result in (unknown, known):
            self.assertEqual(result["inbox_status"], "not_attempted")
            self.assertNotIn(CHAT, result["argument_example"])

    def test_outbound_and_return_queue_show_only_the_applicable_direction(self):
        outward = self.send("--from-client","other","--from-session","opaque","--one-way",client="antigravity")
        self.assertEqual(outward["error_code"], "DELIVERY_MODE_UNSUPPORTED")
        self.assertIn("--queue for this letter", outward["argument_example"])
        back = self.send("--from-client","other","--from-session","opaque","--return-queue")
        self.assertIn("queues replies back", back["error_message"])
        self.assertIn("--return-session MY_CHAT --return-queue", back["argument_example"])
        self.assertNotIn(CHAT, back["argument_example"])
        unknown = self.send("--return-queue")
        self.assertIn("--from-session MY_CHAT", unknown["argument_example"])

    def test_registry_is_used_only_for_identified_local_conditions(self):
        for flags, expected in (
                (("--return-client","codex"), diagnostics.LocalArgument.RETURN),
                (("--wait-reply","121"), diagnostics.LocalArgument.WAIT_RANGE),
                (("--wait-reply","5","--return-queue"), diagnostics.LocalArgument.WAIT_ROUTE),
                (("--one-way","--return-session",CHAT), diagnostics.LocalArgument.ONE_WAY)):
            with self.subTest(flags=flags):
                failed = self.send(*flags)
                self.assertEqual((failed["error_message"],failed["argument_example"]), expected.value)
        with patch.object(main, "_parse_and_run", side_effect=ValueError(PRIVATE)):
            arbitrary = self.send()
        self.assertNotIn("argument_example", arbitrary)
        self.assertNotIn("private-machine", str(arbitrary))
        for code in ("CLI_ARGUMENT_ERROR", "UNKNOWN_PEER_CODE"):
            forged = {"ok":False, "error_code":code, "error_message":PRIVATE, "argument_example":PRIVATE}
            with patch.object(transport, "_json_request", return_value=forged):
                remote = transport.peer_request("peer", {"service":"msg","action":"deliver"}, 1, root=self.root)
            self.assertEqual(remote["error_code"], code)
            self.assertNotIn("argument_example", remote)
            self.assertNotIn("private-machine", str(remote))
        self.assertNotIn("argument_example", diagnostics.error_view(diagnostics.LocalArgumentError(diagnostics.LocalArgument.RETURN)))

    def test_local_mcp_syntax_example_and_verified_drift_are_independent(self):
        for drift in (False, True):
            with self.subTest(drift=drift), patch.object(inprocess_cli, "runtime_metadata", return_value={"reload_required":drift}):
                result = inprocess_cli.invoke(["msg","reply","original","--text-file="+PRIVATE], root=self.root)
                self.assertIn("xdev_msg(action='reply', arguments=[", result["argument_example"])
                self.assertEqual("reload_hint" in result, drift)
                self.assertNotIn("private-machine", str(result))

    def test_waiting_caller_example_matches_the_callers_options(self):
        issue = diagnostics.LocalArgument.WAITING_CALLER
        failure = diagnostics.LocalArgumentError(issue)
        # --queue is a delivery option both grammars accept; on a reply to a waiting caller it raises WAITING_CALLER.
        argv = ["msg","reply","original","--queue","--text","fixture"]
        with patch.object(main, "_parse_and_run", side_effect=failure):
            tool = inprocess_cli.invoke(list(argv), root=self.root)
            with cli_result.capture():
                local = main.main(list(argv))
        with patch.object(main, "_serve_one", side_effect=failure), cli_result.capture():
            remote = main.main(["_rpc"])
        # MCP and tool callers have no --text-file option: they get the tool-call form.
        self.assertEqual(tool["error_message"], issue.value[0])
        self.assertEqual(tool["argument_example"], "xdev_msg(action='reply', arguments=['ORIGINAL_ID', '--text', 'REPLY'])")
        self.assertNotIn("--text-file", tool["argument_example"])
        # The local CLI (xdev.cmd) keeps the file form; a remote request gets no example at all.
        self.assertEqual((local["error_message"], local["argument_example"]),
                         (issue.value[0], "xdev msg reply ORIGINAL_ID --text-file REPLY_FILE"))
        self.assertEqual(remote, {"ok":False, "error_code":"ValueError", "error_message":"The device rejected the request."})
        # The fix is confined to WAITING_CALLER: another local issue keeps its registry example on the tool path.
        with patch.object(main, "_parse_and_run", side_effect=diagnostics.LocalArgumentError(diagnostics.LocalArgument.RETURN)):
            other = inprocess_cli.invoke(list(argv), root=self.root)
        self.assertEqual(other["argument_example"], diagnostics.LocalArgument.RETURN.value[1])

    def test_local_cli_has_the_same_validated_fix(self):
        env = {**os.environ, "XDEV_HOME":str(self.root), "CODEX_THREAD_ID":"", "CLAUDE_CODE_SESSION_ID":""}
        cli = subprocess.run([sys.executable, "-B", "-m", "src.cli.main", "msg", "send", "--to", "station",
                              "--client", "codex", "--session", CHAT, "--text","fixture","--return-client","codex"],
                             cwd=Path(__file__).resolve().parents[1], env=env, capture_output=True, encoding="utf-8", timeout=30)
        self.assertEqual(cli.returncode, 1, cli.stderr)
        result = json.loads(cli.stdout)
        self.assertEqual(result["argument_example"], "--return-client MY_APP --return-session MY_CHAT")
