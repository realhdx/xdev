"""Local background inbox waits must only complete for actionable mail in their own chat."""

import asyncio
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from src.adapters import inprocess_cli
from src.runtime import messages
from tests import test_inbox_subscription as fixture


@unittest.skipUnless(sys.platform in ("win32", "linux"), "requires a supported filesystem watcher")
class InboxUntilMail(unittest.TestCase):
    setUp = fixture.InboxSubscription.setUp
    deliver = fixture.InboxSubscription.deliver

    def cli(self, *options):
        env = {key: os.environ[key] for key in ("SystemRoot", "WINDIR", "PATH", "TEMP", "TMP", "HOME",
                                               "USERPROFILE", "LANG", "LC_ALL") if key in os.environ}
        env["XDEV_HOME"] = str(self.root)
        proc = subprocess.Popen([sys.executable, "-B", "-m", "src.cli.main", "msg", "inbox", *options],
                                cwd=Path(__file__).resolve().parents[1], env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
        def close():
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=10)
            proc.stdout.close()
            proc.stderr.close()
        self.addCleanup(close)
        return proc

    def test_two_host_tasks_resume_independently_and_leave_mail_unread(self):
        self.deliver("old")
        messages.handle(self.root, "receipt", {"id": "old", "reader_endpoint": self.room})
        self.deliver("pure-ack", kind="receipt", reply_to="old")
        a = self.cli("--until-mail", "--as-client", "writer", "--as-session", "room-a", "--after-seq", "0")
        b = self.cli("--until-mail", "--as-client", "writer", "--as-session", "room-b")
        with self.assertRaises(subprocess.TimeoutExpired):
            a.communicate(timeout=0.7)
        self.deliver("for-b", self.neighbor)
        out, err = b.communicate(timeout=10)
        self.assertEqual(b.returncode, 0, err)
        self.assertEqual([m["id"] for m in json.loads(out)["messages"]], ["for-b"])
        self.assertIsNone(a.poll())
        sent = self.deliver("for-a", kind="reply", reply_to="old")
        out, err = a.communicate(timeout=10)
        self.assertEqual(a.returncode, 0, err)
        result = json.loads(out)
        self.assertEqual(result["status"], "received")
        self.assertEqual(result["cursor"], sent["seq"])
        self.assertEqual([m["id"] for m in result["messages"]], ["for-a"])
        self.assertEqual(result["messages"][0]["reply_to"], "old")
        self.assertNotIn("private body", out)
        self.assertIsNone(messages.handle(self.root, "wait", {"id": "for-a", "timeout": 0})["message"]["read_at"])

    def test_internal_idle_window_does_not_finish_the_task_or_request_github_poll(self):
        attempts = []
        bounded = messages._await_inbox
        def windows(root, timeout, scan, **kwargs):
            attempts.append((timeout, kwargs))
            if len(attempts) == 3:
                self.deliver("new")
            return bounded(root, 0, scan)
        with patch.object(messages, "_await_inbox", side_effect=windows):
            result = messages.wait_inbox(self.root, {"recipient_endpoint": self.room}, until_mail=True)
        self.assertEqual([m["id"] for m in result["messages"]], ["new"])
        self.assertEqual(attempts, [(60, {})] * 3)

    def test_host_can_cancel_and_a_new_wait_observes_backlog(self):
        pending = self.cli("--until-mail", "--as-client", "writer", "--as-session", "room-a")
        with self.assertRaises(subprocess.TimeoutExpired):
            pending.communicate(timeout=0.7)
        pending.terminate()
        out, _ = pending.communicate(timeout=10)
        self.assertEqual(out, "")
        self.deliver("during-stop")
        resumed = self.cli("--until-mail", "--as-client", "writer", "--as-session", "room-a")
        out, err = resumed.communicate(timeout=10)
        self.assertEqual(resumed.returncode, 0, err)
        self.assertEqual([m["id"] for m in json.loads(out)["messages"]], ["during-stop"])

    def test_only_the_local_cli_and_its_own_chat_can_request_an_unbounded_wait(self):
        identity = ["--as-client", "writer", "--as-session", "room-a"]
        for flags in ([], ["--device-inbox", *identity], ["--host", "peer", *identity],
                      ["--to-client", "writer", "--to-session", "room-b", *identity], ["--wait", "0", *identity]):
            with self.subTest(flags=flags):
                proc = self.cli("--until-mail", *flags)
                proc.communicate(timeout=10)
                self.assertNotEqual(proc.returncode, 0)
        bounded = inprocess_cli.invoke(["msg", "inbox", "--wait", "0", *identity], root=self.root)
        self.assertEqual(bounded["status"], "timeout")
        for action in ("inbox", "list"):
            result = inprocess_cli.invoke(["msg", action, "--until-mail", *identity], root=self.root)
            self.assertFalse(result["ok"])
        self.assertNotIn("--until-mail", inprocess_cli.help_text("msg", "inbox"))
        self.assertIn("--until-mail", inprocess_cli.help_text("msg", "inbox", local_mail_input=True))

    @unittest.skipUnless(importlib.util.find_spec("mcp"), "requires the optional official MCP SDK")
    def test_stdio_mcp_rejects_the_option_and_remains_responsive(self):
        from mcp import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client

        async def check(log):
            params = StdioServerParameters(command=sys.executable, args=["-B", "-m", "src.cli.main", "mcp"],
                                         cwd=Path(__file__).resolve().parents[1], env={"XDEV_HOME": str(self.root)})
            meta = {"xdev/session": {"client": "writer", "session": "room-a"}}
            async with stdio_client(params, errlog=log) as (reads, writes), ClientSession(reads, writes) as client:
                await client.initialize()
                async def inbox(args):
                    return await asyncio.wait_for(client.call_tool("xdev_msg", {"action": "inbox", "arguments": args},
                                                                   meta=meta), timeout=5)
                denied = await inbox(["--until-mail"])
                self.assertFalse(denied.structuredContent["ok"])
                available = await inbox(["--wait", "0"])
                self.assertEqual(available.structuredContent["status"], "timeout")

        with (self.root / "mcp.log").open("w", encoding="utf-8") as log:
            asyncio.run(check(log))
