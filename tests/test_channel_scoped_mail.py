"""Claude Channels mail permissions. All letters, registrations and native calls are test-local."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from src.adapters import caller_context, official_channel
from src.runtime import mail_lifecycle, messages


TARGET = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
AUTHOR = {"device": "station", "client": "codex", "session": OTHER}
CALLBACK = {**AUTHOR, "delivery": "queue"}


class ScopedMailTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "config.json").write_text('{"device":"station"}', encoding="utf-8")
        self.host = self.enterContext(patch.object(official_channel, "_own_host",
                                     return_value={"engine_pid": 101, "engine_start": 1234}))
        self.enterContext(patch("src.adapters.codex_receiver._private"))
        self.enterContext(patch("src.runtime.transport.home", return_value=self.root))
        self.enterContext(patch("src.runtime.wake_worker.ensure", return_value="no_work"))
        self.enterContext(patch("src.adapters.sessions.discover", return_value={"status": "ready"}))
        self.notify = self.enterContext(patch("src.adapters.sessions.notify", return_value={"ok": True, "status": "queued"}))
        self.enterContext(caller_context.bind(None))
        self.bind(TARGET)
        self.channel = official_channel.Channel(self.root, "claude")

    def bind(self, session):
        return official_channel.register_hook(self.root, "claude", {"hook_event_name": "SessionStart", "session_id": session})

    def deliver(self, identifier, *, address=None, kind="message", callback=CALLBACK):
        address = address or {"device": "station", "client": "claude-channel", "session": TARGET, "delivery": "queue"}
        envelope = {"id": identifier, "from": "station", "to": "station", "subject": "Draft",
                    "envelope_version": 2, "sender_endpoint": AUTHOR, "recipient_endpoint": address,
                    "recipient_identity": messages.normalize_participant(address), "text": "Local fixture", "kind": kind}
        if callback is not None:
            envelope["reply_endpoint"] = callback
        if kind == "receipt":
            envelope["reply_to"] = "previous-test-letter"
        self.assertEqual(messages.handle(self.root, "deliver", envelope)["status"], "received")

    def stored(self, identifier):
        return messages.handle(self.root, "wait", {"id": identifier, "timeout": 0})["message"]

    def invoke(self, action, /, **args):
        return asyncio.run(self.channel.tool("xdev_channel_" + action, args))

    def test_read_and_reply_use_original_id_literal_body_saved_callback_and_queue(self):
        # Both positional ID and body resemble CLI options and must survive both parser passes.
        letter = "--session"
        literal = "--text-file=missing-test-file\n--one-way\n回复原稿 ☕"
        third_chat = {**CALLBACK, "session": "33333333-3333-4333-8333-333333333333"}
        self.deliver(letter, callback=third_chat)
        receipt = official_channel._receipt(self.root, "claude", TARGET, letter)
        self.enterContext(patch.object(official_channel, "_process", side_effect=lambda pid: {
            "same_user":True, "start":1234 if pid == 101 else 5678}))
        self.channel.publish_receiver(self.channel.binding())
        queued = official_channel._submit_locked(self.root, letter, TARGET, client="claude",
                                                timeout=0, recipe_policy="candidate")
        self.assertEqual(queued["error_code"], "OFFICIAL_CHANNEL_TRANSPORT_UNVERIFIED")
        response = self.channel.directory / "responses" / (receipt["notice_id"] + ".json")
        response.write_text(json.dumps({**receipt, "state": "transport_written"}), encoding="utf-8")
        read = self.invoke("read", message_id=letter)
        self.assertEqual((read["status"], read["message"]["id"], read["message"]["text"]), ("read", letter, "Local fixture"))
        self.assertEqual(read["message"]["sender_endpoint"], AUTHOR)
        self.assertEqual(read["message"]["recipient_identity"]["session"], TARGET)
        self.assertEqual(read["message"]["reply_endpoint"], third_chat)
        self.assertEqual(json.loads(response.read_text(encoding="utf-8"))["state"], "read")
        self.assertEqual(self.stored(letter)["read_by_endpoint"]["session"], TARGET)
        with (patch("src.cli.letters.read_body_file", side_effect=AssertionError("body was interpreted as a path")),
              patch("src.cli.main.read_body_file", side_effect=AssertionError("body was interpreted as a path"))):
            result = self.invoke("reply", message_id=letter, text=literal)
            again = self.invoke("reply", message_id=letter, text=literal)
        self.assertTrue(result["ok"], result)
        self.assertEqual((result["reply_to"], result["requested_delivery_mode"]), (letter, "queue"))
        self.assertEqual((again["id"], again["inbox_status"]), (result["id"], "duplicate"))
        answer = self.stored(result["id"])
        self.assertEqual((answer["reply_to"], answer["text"], answer["recipient_endpoint"]), (letter, literal, third_chat))
        self.assertEqual(answer["sender_endpoint"]["session"], TARGET)
        self.assertEqual((answer["reply_endpoint"]["client"], answer["reply_endpoint"]["delivery"]), ("claude-channel", "queue"))
        self.notify.assert_called_once()

    def test_wrong_session_profile_device_only_receipt_and_missing_ids_hide_contents(self):
        self.deliver("wrong", address={"device":"station","client":"claude","session":OTHER})
        self.deliver("profile", address={"device":"station","client":"claude","session":TARGET,"claude_home":"C:/fixture/profile"})
        self.deliver("receipt-only", kind="receipt")
        messages.handle(self.root, "deliver", {"id":"legacy","from":"station","to":"station","text":"unscoped"})
        for identifier in ("wrong", "profile", "legacy", "receipt-only", "absent"):
            for action, extra in (("read", {}), ("reply", {"text": "never sent"})):
                with self.subTest(identifier=identifier, action=action):
                    result = self.invoke(action, message_id=identifier, **extra)
                    self.assertEqual(result, {"ok": False, "status": "unavailable", "error_code": "CHANNEL_LETTER_UNAVAILABLE"})
            if identifier != "absent":
                self.assertIsNone(self.stored(identifier)["read_at"])
        self.notify.assert_not_called()

    def test_recall_cannot_be_read_or_answered(self):
        self.deliver("recalled")
        self.assertTrue(mail_lifecycle.apply(self.root, {"op":"recall","id":"recalled","actor":AUTHOR})["ok"])
        for action, extra in (("read", {}), ("reply", {"text": "late"})):
            self.assertEqual(self.invoke(action, message_id="recalled", **extra)["error_code"], "MESSAGE_RECALLED")
        self.assertIsNone(self.stored("recalled")["read_at"])
        self.notify.assert_not_called()

    def test_missing_callback_does_not_fall_back_to_another_address(self):
        self.deliver("one-way", callback=None)
        result = self.invoke("reply", message_id="one-way", text="sample")
        self.assertFalse(result["ok"], result)
        self.notify.assert_not_called()

    def test_binding_must_remain_unique_and_match_live_process_birth(self):
        self.deliver("own")
        saved = self.host.return_value
        for changed in (None, {"engine_pid": 101, "engine_start": 9876}):
            self.host.return_value = changed
            self.assertEqual(self.invoke("read", message_id="own")["error_code"], "CHANNEL_SESSION_BINDING_REQUIRED")
        self.host.return_value = saved
        self.bind(OTHER)
        self.assertEqual(self.invoke("reply", message_id="own", text="no")["error_code"], "CHANNEL_SESSION_BINDING_REQUIRED")
        self.assertIsNone(self.stored("own")["read_at"])
        self.notify.assert_not_called()

    def test_calls_cannot_supply_addresses_files_or_commands(self):
        self.deliver("own")
        for action, params in (("read", {"host": "other"}), ("read", {"action":"forward"}),
                               ("reply", {"text":"x","to":OTHER}), ("reply", {"text_file":"file"}),
                               ("reply", {"text":"x","arguments":["--wait-reply","3"]}),
                               ("reply", {"text":"x","recipients":[AUTHOR]}),
                               ("reply", {"text":""}), ("reply", {"text":"x"*65537})):
            with self.subTest(action=action, keys=list(params)):
                self.assertFalse(self.invoke(action, message_id="own", **params)["ok"])
        for identifier in ("", "x"*129, None, ["own"]):
            self.assertFalse(self.invoke("read", message_id=identifier)["ok"])
        self.assertIsNone(self.stored("own")["read_at"])
        self.notify.assert_not_called()

    @unittest.skipUnless(importlib.util.find_spec("mcp"), "requires the optional MCP SDK")
    def test_notice_identifies_narrow_tools_without_recording_a_read(self):
        self.deliver("notice")
        with patch.object(official_channel, "_process", return_value={"same_user":True, "start":1234}):
            own = self.channel.publish_receiver(self.channel.binding())
            receipt = official_channel._receipt(self.root, "claude", TARGET, "notice")
            request = {**receipt, "server_pid":own["server_pid"], "server_start":own["server_start"]}
            path = self.channel.directory / "requests" / (receipt["notice_id"] + ".json")
            path.write_text(json.dumps(request), encoding="utf-8")
            peer = SimpleNamespace(send_notification=AsyncMock())
            asyncio.run(self.channel.pump_once(peer))
        peer.send_notification.assert_awaited_once()
        meta = peer.send_notification.await_args.args[0].params["meta"]
        self.assertEqual((meta["message_id"], meta["read_tool"], meta["reply_tool"]),
                         ("notice", "xdev_channel_read", "xdev_channel_reply"))
        self.assertIsNone(self.stored("notice")["read_at"])

    @unittest.skipUnless(sys.platform == "win32" and importlib.util.find_spec("mcp"), "requires Windows and the optional MCP SDK")
    def test_stdio_read_and_linked_reply_in_bound_host_fixture(self):
        from mcp import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client

        # Only the native host and its queue are simulated. The SDK, MCP server,
        # SessionStart binding, CLI parser, persisted inbox and replies are real.
        async def check(log):
            runner = "import sys; sys.path.insert(0, 'tests'); from test_channel_scoped_mail import serve_bound_fixture; serve_bound_fixture()"
            params = StdioServerParameters(command=sys.executable, args=["-B", "-c", runner],
                cwd=Path(__file__).resolve().parents[1], env={"XDEV_HOME":str(self.root)})
            async with stdio_client(params, errlog=log) as streams, ClientSession(*streams) as peer:
                await peer.initialize()
                await peer.list_tools()
                read = await peer.call_tool("xdev_channel_read", {"message_id":"--stdio"})
                self.assertFalse(read.isError, read)
                self.assertEqual(read.structuredContent["message"]["text"], "Local fixture")
                reply = await peer.call_tool("xdev_channel_reply", {"message_id":"--stdio","text":"--text-file=literal"})
                self.assertFalse(reply.isError, reply)
                answer = self.stored(reply.structuredContent["id"])
                self.assertEqual((answer["reply_to"], answer["text"]), ("--stdio","--text-file=literal"))
                self.assertEqual(answer["recipient_endpoint"], {**AUTHOR, "delivery":"queue"})

        self.deliver("--stdio")
        with open(os.devnull, "w") as log:
            asyncio.run(check(log))


def serve_bound_fixture():
    root = Path(os.environ["XDEV_HOME"])
    host = {"engine_pid": 101, "engine_start": 1234}
    with (patch.object(official_channel, "_own_host", return_value=host),
          patch.object(official_channel, "_process", return_value={"same_user":True, "start":1234}),
          patch("src.adapters.codex_receiver._private"),
          patch("src.adapters.sessions.discover", return_value={"status":"ready"}),
          patch("src.adapters.sessions.notify", return_value={"ok":True, "status":"queued"}),
          patch("src.runtime.wake_worker.ensure", return_value="no_work")):
        official_channel.register_hook(root, "claude", {"hook_event_name":"SessionStart","session_id":TARGET})
        asyncio.run(official_channel.serve(root, "claude"))


@unittest.skipUnless(sys.platform == "win32" and importlib.util.find_spec("mcp"), "requires Windows and the optional MCP SDK")
class ScopedMailStdioTests(unittest.TestCase):
    def test_discovery_schema_and_unbound_call_over_real_stdio(self):
        from mcp import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client

        async def check(root, log, host):
            params = StdioServerParameters(command=sys.executable, args=["-B","-m","src.adapters.official_channel","--client",host],
                cwd=Path(__file__).resolve().parents[1], env={"XDEV_HOME":str(root)})
            async with stdio_client(params, errlog=log) as streams, ClientSession(*streams) as peer:
                await peer.initialize()
                tools = {tool.name: tool.inputSchema for tool in (await peer.list_tools()).tools}
                common = {"xdev_channel_msg","xdev_channel_status","xdev_channel_receipt"}
                receipt = tools["xdev_channel_receipt"]
                self.assertEqual(set(receipt["required"]), {"message_id"})
                self.assertEqual(set(receipt["properties"]), {"message_id", "channel_event"})
                self.assertFalse(receipt["additionalProperties"])
                if host == "workbuddy":
                    self.assertEqual(set(tools), common)
                    return
                self.assertEqual(set(tools), common | {"xdev_channel_read","xdev_channel_reply"})
                for name, required in (("xdev_channel_read", {"message_id"}), ("xdev_channel_reply", {"message_id","text"})):
                    self.assertEqual(set(tools[name]["required"]), required)
                    optional = {"channel_event"} if name == "xdev_channel_read" else set()
                    self.assertEqual(set(tools[name]["properties"]), required | optional)
                    self.assertFalse(tools[name]["additionalProperties"])
                    arguments = {"message_id":"letter"}
                    if name.endswith("reply"):
                        arguments["text"] = "sample"
                    refusal = await peer.call_tool(name, arguments)
                    self.assertTrue(refusal.isError)
                    self.assertEqual(refusal.structuredContent["error_code"], "CHANNEL_SESSION_BINDING_REQUIRED")
                    extras = await peer.call_tool(name, {**arguments, "to":"another"})
                    self.assertTrue(extras.isError)
        with tempfile.TemporaryDirectory() as directory, open(os.devnull, "w") as log:
            root = Path(directory)
            (root / "config.json").write_text('{"device":"station"}', encoding="utf-8")
            for host in ("claude", "workbuddy"):
                asyncio.run(check(root, log, host))
