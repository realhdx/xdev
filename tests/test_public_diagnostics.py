"""Local and remote diagnostics must not echo private exception text or alter an addressed payload."""

import asyncio
from contextlib import closing
import io
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from src.adapters import inprocess_cli, mcp_stdio
from src.cli import main
from src.runtime import cli_result, mail_routes, transport


PRIVATE = r"C:\private-fixture\profile\private-mail-token"


class PublicDiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "config.json").write_text(json.dumps({"device": "alpha", "peers": {"beta": {}}}))

    def test_inprocess_and_remote_exception_types_survive_without_their_text(self):
        for exception in (ValueError, RuntimeError, OSError, PermissionError, sqlite3.OperationalError, KeyError):
            with self.subTest(exception=exception):
                with patch.object(main, "_parse_and_run", side_effect=exception(PRIVATE)):
                    local = inprocess_cli.invoke(["msg", "whoami"], root=self.root)
                stream = SimpleNamespace(buffer=io.BytesIO(b'{"service":"msg","action":"deliver"}'))
                with patch.object(main.sys, "stdin", stream), cli_result.capture(), \
                        patch.object(main, "_request", side_effect=exception(PRIVATE)):
                    remote = main._serve_one(self.root)
                for result in (local, remote):
                    self.assertFalse(result["ok"])
                    self.assertEqual(result["error_code"], exception.__name__)
                    self.assertNotIn("private-mail-token", json.dumps(result))
                    self.assertTrue(result["error_message"])

    def test_rpc_can_lose_confirmation_after_mailbox_commit(self):
        from src.runtime import delivery_status, messages
        envelope = {"id": "rpc-commit", "from": "beta", "to": "alpha", "text": "isolated letter"}
        frame = {"service": "msg", "action": "deliver", "payload": envelope}
        stream = SimpleNamespace(buffer=io.BytesIO(json.dumps(frame).encode()))
        dispatch = main._request

        def lose_confirmation(*args):
            self.assertEqual(dispatch(*args)["status"], "received")
            raise sqlite3.OperationalError(PRIVATE)

        with patch.object(main.sys, "stdin", stream), cli_result.capture(), \
                patch.object(main, "_request", side_effect=lose_confirmation):
            result = main._serve_one(self.root)
        self.assertNotIn(PRIVATE, str(result))
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(delivery_status.summarize(result)["retry"], "check_same_id")
        self.assertEqual(messages.handle(self.root, "wait", {"id": "rpc-commit", "timeout": 0})["message"]["id"],
                         "rpc-commit")

    def test_arguments_and_worker_startup_do_not_echo_parser_or_system_values(self):
        local = inprocess_cli.invoke(["who", "--" + PRIVATE], root=self.root)
        self.assertFalse(local["ok"])
        self.assertEqual(local["error_code"], "CLI_ARGUMENT_ERROR")
        self.assertNotIn("private-mail-token", json.dumps(local))
        with patch.object(mcp_stdio, "_invoke", side_effect=PermissionError(PRIVATE)):
            result = asyncio.run(mcp_stdio._dispatch(["who"], 2))
        self.assertEqual(result["error_code"], "PermissionError")
        self.assertNotIn("private-mail-token", json.dumps(result))

    def test_remote_receipt_is_projected_without_editing_letter_or_command_output(self):
        legacy = {"ok": False, "error_code": "OSError", "error_message": PRIVATE, "inbox_status": "unknown"}
        with patch.object(transport, "_json_request", return_value=legacy):
            remote = transport.peer_request("beta", {"service": "msg", "action": "deliver"}, 2, root=self.root)
        self.assertFalse(remote["ok"])
        self.assertEqual(remote["inbox_status"], "unknown")
        self.assertEqual(remote["error_code"], "OSError")
        self.assertNotIn("private-mail-token", json.dumps(remote))
        self.assertEqual(legacy["error_message"], PRIVATE)
        for service, action, payload in (("msg", "list", {"items": [{"text": PRIVATE}]}),
                                         ("exec", "run", {"stdout": PRIVATE})):
            with self.subTest(service=service), patch.object(transport, "_json_request", return_value={"ok": True, **payload}):
                result = transport.peer_request("beta", {"service": service, "action": action}, 2, root=self.root)
                self.assertEqual(result, {"ok": True, **payload})

    def test_route_failure_and_replay_hide_reasons_and_keep_durable_state_unchanged(self):
        def submit(carrier):
            if carrier == "relay":
                raise mail_routes.NotSubmitted(PRIVATE)
            raise sqlite3.OperationalError(PRIVATE)

        result = mail_routes.send(self.root, "beta", "fixture", ("relay", "github"), submit)
        self.assertEqual(result["status"], "submission_unconfirmed")
        self.assertEqual(result["error_code"], "OperationalError")
        self.assertNotIn("private-mail-token", json.dumps(result))
        saved = {"ok": False, "transport": "github", "status": "submission_unconfirmed",
                 "route_attempts": [{"transport": "relay", "status": "not_submitted", "reason": PRIVATE}]}
        with closing(sqlite3.connect(self.root / "state" / "sent-mail.sqlite3")) as db:
            db.execute("UPDATE mail_route_claims SET receipt=? WHERE id='fixture'", (json.dumps(saved),))
            db.commit()
            cached = mail_routes.send(self.root, "beta", "fixture", ("github",), None)
            self.assertTrue(cached["route_reused"])
            self.assertEqual(cached["route_attempts"][0]["status"], "not_submitted")
            self.assertNotIn("private-mail-token", json.dumps(cached))
            stored = db.execute("SELECT receipt FROM mail_route_claims WHERE id='fixture'").fetchone()[0]
            self.assertEqual(json.loads(stored), saved)

    def test_local_argument_guidance_from_real_validation_sites(self):
        valid_chat = "b3342b33-7976-4661-b022-e7e2eb452e28"
        send = ["msg", "send", "--as-device", "--one-way", "--client", "claude"]
        unknown_device = "Unknown device address. Use local, this device, or a configured peer."
        cases = [
            (send + ["--session", valid_chat, "--text", "test"],
             "Provide --to or a --reply-to with a stored callback", False),
            (send + ["--to", "alpha", "--session", valid_chat, "--text", "x" * 65537],
             "Message text exceeds 65,536 characters; --text-file has the same limit. "
             "Keep the full text in a file and send a short letter naming the device, absolute path and SHA-256 "
             "(xdev file stat PATH --with-sha256). A reader on another device can view or copy that file with "
             "xdev file only over an SSH route between the devices; without one, split the text into numbered letters.",
             False),
            (send + ["--to", "alpha", "--session", valid_chat, "--text", "test", "--subject", "S" * 97],
             "A subject is one nonempty line of up to 48 full-width or 96 half-width characters, "
             "without control characters. Put details in the body.", False),
            (["recipe", "list", "--client", "unregistered-private-mail-token"],
             "This adapter has no default learning scope. Use recipe scopes for stored scopes", False),
            (send + ["--to", "alpha", "--session", PRIVATE, "--text", "test"],
             "Supply the canonical UUID of the existing chat.", False),
            (send + ["--to", "unknown-" + PRIVATE, "--session", valid_chat, "--text", "test"],
             unknown_device, True),
        ]
        for argv, expected, unknown in cases:
            with self.subTest(expected=expected):
                mcp = inprocess_cli.invoke(argv, root=self.root)
                with cli_result.capture(), patch.object(transport, "home", return_value=self.root):
                    cli = main.main(argv)
                for result, code in ((cli, "UnknownDeviceError"), (mcp, "CLI_ARGUMENT_ERROR")):
                    self.assertIs(result["ok"], False)
                    self.assertNotIn("private-mail-token", json.dumps(result))
                    self.assertEqual(result["error_message"], expected)
                    self.assertEqual(result["error_code"], code if unknown else "ValueError")

    def test_local_body_file_errors_name_the_fix_without_the_path(self):
        # The tool callers have no --text-file option, so these errors come only from the local CLI.
        valid_chat = "b3342b33-7976-4661-b022-e7e2eb452e28"
        not_utf8 = self.root / "private-mail-token-utf16.txt"
        not_utf8.write_bytes("line one\r\nline two".encode("utf-16"))
        missing = self.root / "private-mail-token-missing.txt"
        expected = ("--text-file must name an existing UTF-8 text file, not a folder. Pass its full path. "
                    "In Windows PowerShell 5.1, save the body with Set-Content -Encoding utf8.")
        for path in (not_utf8, missing):
            with self.subTest(path=path.name):
                argv = ["msg", "send", "--as-device", "--one-way", "--client", "claude", "--to", "alpha",
                        "--session", valid_chat, "--text-file", str(path)]
                with cli_result.capture(), patch.object(transport, "home", return_value=self.root):
                    cli = main.main(argv)
                self.assertEqual((cli["ok"], cli["error_code"], cli["error_message"], cli.get("argument_example")),
                                 (False, "ValueError", expected, "--text-file FULL_PATH_TO_UTF8_FILE"))
                self.assertNotIn("private-mail-token", json.dumps(cli))

    def test_remote_and_unclassified_errors_cannot_supply_local_guidance(self):
        from src.adapters import sessions
        from src.runtime.device_names import UnknownDeviceError
        from src.runtime.diagnostics import LocalArgumentError, error_view

        with self.assertRaises(ValueError) as known:
            sessions.canonical_session("claude", PRIVATE)
        # The real validator may provide local help, but the peer RPC cannot publish it.
        for error in (known.exception, UnknownDeviceError(PRIVATE)):
            stream = SimpleNamespace(buffer=io.BytesIO(b'{"service":"msg","action":"deliver"}'))
            with patch.object(main.sys, "stdin", stream), cli_result.capture(), \
                    patch.object(main, "_request", side_effect=error):
                remote = main._serve_one(self.root)
            self.assertNotIn("UUID", remote["error_message"])
            self.assertNotIn("configured peer", remote["error_message"])
            self.assertNotIn("argument_example", remote)
            self.assertNotIn("private-mail-token", json.dumps(remote))
        # The subject, body and body-file corrections stay local; a peer gets the generic sentence.
        from src.runtime.diagnostics import LocalArgument
        for issue in (LocalArgument.SUBJECT, LocalArgument.BODY_EMPTY, LocalArgument.BODY_FILE, LocalArgument.TEXT_LIMIT):
            stream = SimpleNamespace(buffer=io.BytesIO(b'{"service":"msg","action":"deliver"}'))
            with patch.object(main.sys, "stdin", stream), cli_result.capture(), \
                    patch.object(main, "_request", side_effect=LocalArgumentError(issue)):
                remote = main._serve_one(self.root)
            self.assertEqual((remote["ok"], remote["error_code"], remote["error_message"]),
                             (False, "ValueError", "The device rejected the request."))
            self.assertNotIn("argument_example", remote)
        unregistered = LocalArgumentError(SimpleNamespace(value=(PRIVATE, PRIVATE)))
        self.assertNotIn("private-mail-token", json.dumps(error_view(unregistered, local_arguments=True)))
        plain = inprocess_cli.invoke(["recipe", "scopes", "unexpected"], root=self.root)
        self.assertNotIn("Use scopes with an optional", plain["error_message"])
        # Equal wording from another origin gives the caller no authority to expose it.
        for raw in (PRIVATE, "Provide --to or a --reply-to with a stored callback"):
            with patch.object(main, "_parse_and_run", side_effect=ValueError(raw)):
                untyped = inprocess_cli.invoke(["who"], root=self.root)
            self.assertNotIn(raw, json.dumps(untyped))
            self.assertNotIn("argument_example", untyped)
