"""R06 C1/C2: offline Channels dispatch -> read -> sender evidence, without a real MCP host."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import sys
import tempfile
import unittest

from src.adapters import official_channel as ch


CHAT = "00000000-0000-4000-a000-000000000001"
RECEIPT = "explicit_native_tool_receipt"


def stamp(seconds):
    return (datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=seconds)).isoformat(timespec="milliseconds")


def finish(task):
    """Every boundary is inline. No asyncio runner, sockets or real MCP."""
    try:
        task.send(None)
    except StopIteration as done:
        return done.value
    raise AssertionError("unexpected asynchronous operation")


class Notification(SimpleNamespace):
    @classmethod
    def __class_getitem__(cls, args):
        return cls


class ChannelAttributionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.directory = self.root / "state" / "official-channels" / "claude"
        for part in ("requests", "responses"):
            (self.directory / part).mkdir(parents=True)
        host = {"engine_pid": 123, "engine_start": 456}
        self.owner = {**host, "server_pid": 4, "server_start": 5, "session": CHAT}
        self.item = {"id": "letter", "to": "station", "from": "station", "received_at": stamp(0),
                     "sender_endpoint": None, "sender_identity_source": "explicit", "recipient_identity":
                     {"device": "station", "client": "claude", "session": CHAT}}
        self.read_at = stamp(2)
        self.scope = "session"
        self.now = stamp(1)
        self.sent = []
        self.calls = 0
        self.enterContext(patch("src.adapters.codex_receiver._private"))
        self.enterContext(patch.object(ch, "_own_host", return_value=host))
        self.enterContext(patch.object(ch, "_available_receiver", return_value=self.owner))
        self.enterContext(patch.object(ch, "legacy_prior", return_value=None))
        self.enterContext(patch.object(ch, "_now", side_effect=lambda: self.now))
        self.enterContext(patch.object(ch.transport, "node", return_value="station"))
        self.enterContext(patch.object(ch.transport, "directory", return_value=SimpleNamespace(same=lambda a, b: a == b)))
        self.enterContext(patch.object(ch.messages, "matches_participant", return_value=True))
        self.enterContext(patch.object(ch.messages, "handle", side_effect=self.local_mail))
        self.enterContext(patch.object(ch.inprocess_cli, "invoke", side_effect=lambda *a, **k: self.read_result()))
        self.enterContext(patch.dict(sys.modules, {"mcp.types": SimpleNamespace(Notification=Notification)}))
        self.body = self.enterContext(patch("src.adapters.notices.body", return_value="local notice"))
        self.channel = ch.Channel(self.root, "claude")
        self.channel.binding = lambda: self.owner
        self.channel.publish_receiver = lambda binding: self.owner
        self.receipt = ch._receipt(self.root, "claude", CHAT, "letter")
        self.response = self.directory / "responses" / (self.receipt["notice_id"] + ".json")

    def read_result(self):
        return {"id": "letter", "ok": True, "status": "read", "read_at": self.read_at, "message": self.item,
                "host": "station", "read_scope": self.scope, "read_by_endpoint": self.item["recipient_identity"]}

    def local_mail(self, root, action, params):
        self.assertEqual(root, self.root)
        self.assertIn(action, ("wait", "receipt"))
        return self.read_result() if action == "receipt" else {"message": self.item}

    def take(self, tool, event):
        if tool == "generic":
            task = self.channel.tool("xdev_channel_msg", {"action": "read", "arguments": ["letter"]})
            async def inline(fn, *args, **kwargs):
                return fn(*args, **kwargs)
            with patch.object(ch.asyncio, "to_thread", new=inline):
                answer = finish(task)
        else:
            args = {"message_id": "letter"}
            if event is not None:
                args["channel_event"] = event
            if tool == "read":
                answer = self.channel.scoped_mail("xdev_channel_read", args)
            else:
                answer = finish(self.channel.tool("xdev_channel_receipt", args))
        self.assertEqual(answer["status"], "read")
        return answer

    def post(self, tool="read", *, during=False, fail_after=False, override=None, done=2, poll_first=False):
        async def send(notification):
            event = notification.params["meta"]["channel_event"]
            self.sent.append(event)
            if during:
                self.now = stamp(done)
                self.take(tool, event)
                self.assertEqual(ch._read(self.response)["state"], "receipt_pending")
            if fail_after:
                raise RuntimeError("simulated transport error")

        def run_one(_):
            self.calls += 1
            self.assertEqual(self.calls, 1)
            finish(self.channel.pump_once(SimpleNamespace(send_notification=send)))
            if not during and tool:
                self.now = stamp(done)
                event = self.sent[0] if self.sent and override is None else override
                if poll_first:
                    self.take("generic", None)
                self.take(tool, event or None)

        with patch.object(ch.time, "sleep", side_effect=run_one):
            return ch._submit_locked(self.root, "letter", CHAT, client="claude", timeout=5)

    def assert_no_wake(self, result):
        self.assertNotEqual(result.get("read_status"), RECEIPT, result)
        self.assertNotIn("channel_dispatched_at", result)
        self.assertNotIn("channel_receipt_at", result)

    def test_C1_failed_before_io_then_generic_read(self):
        self.body.side_effect = RuntimeError("before transport")
        self.assert_no_wake(self.post(tool="generic"))
        self.assertEqual(self.sent, [])
        self.assertEqual(ch._read(self.response)["state"], "transport_unknown")

    def test_C1_pending_receipt_does_not_overrule_transport_failure(self):
        self.assert_no_wake(self.post(tool="receipt", during=True, fail_after=True))
        self.assertEqual(ch._read(self.response)["state"], "transport_unknown")

    def test_C1_successful_transport_and_mailbox_poll_only(self):
        self.assert_no_wake(self.post(tool="generic"))
        self.assertEqual(ch._read(self.response)["state"], "read")

    def test_C1_narrow_read_without_event_still_works(self):
        self.assert_no_wake(self.post(override=""))

    def test_C1_device_read_cannot_prove_the_chat_received_a_notice(self):
        self.scope = "device"
        self.assert_no_wake(self.post(tool="receipt"))

    def test_C1_receipt_without_event_reports_only_mailbox_read(self):
        self.assert_no_wake(self.post(tool="receipt", override=""))

    def test_C1_mismatched_event_cannot_be_upgraded_by_lookup(self):
        self.assert_no_wake(self.post(override="0" * 32))
        self.assert_no_wake(ch.channel_prior(self.root, "letter", CHAT, client="claude"))

    def test_C2_first_read_has_all_times_replay_has_no_new_proof(self):
        first = self.post()
        self.assertEqual(first["read_status"], RECEIPT)
        self.assertEqual((first["channel_received_at"], first["channel_dispatched_at"], first["channel_receipt_at"]),
                         (stamp(0), stamp(1), stamp(2)))
        original = self.response.read_bytes()
        self.now = stamp(601)
        self.take("receipt", self.sent[0])
        again = ch._submit_locked(self.root, "letter", CHAT, client="claude", timeout=0)
        self.assertTrue(again["repeat_suppressed"] and again["replayed"])
        for key in ("channel_received_at", "channel_dispatched_at", "channel_receipt_at", "channel_event_id"):
            self.assertEqual(first[key], again[key])
        self.assertEqual(self.response.read_bytes(), original)

    def test_F1_generic_poll_then_event_receipt(self):
        self.assertEqual(self.post(tool="receipt", poll_first=True)["read_status"], RECEIPT)
        record = ch._read(self.response)
        self.assertEqual(record["mailbox_read_at"], stamp(2))
        self.assertEqual(record["channel_event"], self.sent[0])
        self.assertEqual(record["channel_dispatched_at"], stamp(1))
        self.assertEqual(record["channel_receipt_at"], stamp(2))

    def test_F2_receipt_after_submit_returns_only_original_proof(self):
        first = self.post(tool=None)
        self.assert_no_wake(first)
        self.assertEqual(first["channel_event_id"], sha256(self.sent[0].encode("ascii")).hexdigest())
        self.assertIsNone(ch.channel_proof(self.root, "letter", CHAT))
        self.now = self.read_at = stamp(4)
        self.take("generic", None)
        self.assertIsNone(ch.channel_proof(self.root, "letter", CHAT))
        self.now = stamp(6)
        self.take("receipt", self.sent[0])
        recorded = self.response.read_bytes()
        self.now = stamp(600)
        with (patch.object(ch, "_atomic", side_effect=AssertionError("status write")),
              patch.object(ch.os, "makedirs", side_effect=AssertionError("directory creation")),
              patch("src.adapters.codex_receiver._private", side_effect=AssertionError("ACL change")),
              patch.object(ch, "_own_host", side_effect=AssertionError("host lookup"))):
            old = ch.channel_proof(self.root, "letter", CHAT, client="claude-channel")
            self.assertEqual(old, ch.channel_proof(self.root, "letter", CHAT))
            self.assertIsNone(ch.channel_proof(self.root, "other", CHAT))
            self.assertIsNone(ch.channel_proof(self.root, "letter", CHAT, client="workbuddy"))
        self.assertTrue(old["repeat_suppressed"] and old["replayed"])
        self.assertEqual(old["read_status"], RECEIPT)
        self.assertNotIn("channel_event", old)
        self.assertEqual(old["channel_event_id"], first["channel_event_id"])
        self.assertEqual((old["channel_received_at"], old["channel_dispatched_at"], old["channel_receipt_at"]),
                         (stamp(0), stamp(1), stamp(6)))
        self.assertEqual(recorded, self.response.read_bytes())

    def test_F2_rejects_changed_or_missing_request(self):
        self.post()
        request = self.directory / "requests" / self.response.name
        original = ch._read(request)
        for key, value in (("message_id", "other"), ("host_instance", "b"*64), ("channel_event", "0"*32),
                           ("channel_received_at", stamp(-1)), ("channel_event", None)):
            with self.subTest(key=key):
                ch._atomic(request, {**original, key: value})
                self.assertIsNone(ch.channel_proof(self.root, "letter", CHAT))
        request.unlink()
        self.assertIsNone(ch.channel_proof(self.root, "letter", CHAT))

    def test_F2_a_generic_read_does_not_move_the_deadline(self):
        self.post(tool="generic")
        self.now = stamp(122)
        self.take("receipt", self.sent[0])
        self.assertIsNone(ch.channel_proof(self.root, "letter", CHAT))

    def test_F2_prior_unknown_dispatch_never_becomes_a_receipt(self):
        self.assert_no_wake(self.post(fail_after=True))
        self.take("receipt", self.sent[0])
        self.assertIsNone(ch.channel_proof(self.root, "letter", CHAT))

    def test_F5_bad_optional_event_allows_mailbox_read_only(self):
        self.post(tool=None)
        self.now = stamp(2)
        for bad in ("", None, "A" * 32):
            args = {"message_id": "letter", "channel_event": bad}
            result = self.channel.scoped_mail("xdev_channel_read", args)
            self.assertEqual(result["status"], "read")
            self.assertEqual(result["channel_admission"], "unverified")
            self.assertEqual(self.take("receipt", bad)["evidence"], "mailbox_read_in_bound_chat")
            self.assertIsNone(ch.channel_proof(self.root, "letter", CHAT))
        self.take("receipt", self.sent[0])
        self.assertEqual(ch.channel_proof(self.root, "letter", CHAT)["read_status"], RECEIPT)

    def test_F6_remote_sender_retains_bounded_wait_for_receipt(self):
        self.item["from"] = "peer"

        async def send(notification):
            self.sent.append(notification.params["meta"]["channel_event"])

        def step(_):
            self.calls += 1
            if self.calls == 1:
                finish(self.channel.pump_once(SimpleNamespace(send_notification=send)))
                self.now = stamp(2)
                self.take("generic", None)
            else:
                self.assertEqual(self.calls, 2)
                self.take("receipt", self.sent[0])

        with patch.object(ch.time, "sleep", side_effect=step):
            result = ch._submit_locked(self.root, "letter", CHAT, client="claude", timeout=5)
        self.assertEqual(result["read_status"], RECEIPT)
        self.assertEqual(self.calls, 2)

    def test_F7_temporarily_unreadable_response_and_pump_recovery(self):
        self.post()
        with patch.object(ch.local_ipc, "read_response", side_effect=PermissionError):
            self.assertIsNone(ch.channel_proof(self.root, "letter", CHAT))
            self.assertEqual(ch.channel_prior(self.root, "letter", CHAT, client="claude")["status"], "unknown")
        self.assertEqual(ch.channel_proof(self.root, "letter", CHAT)["read_status"], RECEIPT)

        class StopHere(RuntimeError):
            pass

        async def transient(_):
            raise PermissionError("temporary lock")

        async def next_cycle(_):
            raise StopHere

        with (patch.object(self.channel, "pump_once", new=transient),
              patch.object(ch.asyncio, "sleep", new=next_cycle)):
            self.assertRaises(StopHere, finish, self.channel.pump(None))

    def test_F8_unlinked_read_does_not_admit_queue(self):
        from src.adapters import delivery_contract, sessions
        ch._atomic(self.response, {**self.receipt, "state": "read"})
        prior = ch.channel_prior(self.root, "letter", CHAT, client="claude")
        self.assertEqual(prior["status"], "already_admitted")
        for name in ("workbuddy", "claude-channel", "codebuddy-channel"):
            result = delivery_contract.acceptance(prior, "queue", sessions.descriptor(name))
            self.assertEqual(result["scope"], "unknown", name)

    def test_C2_receipt_during_successful_write(self):
        self.assertEqual(self.post(tool="receipt", during=True)["read_status"], RECEIPT)

    def test_C2_legacy_read_is_not_a_new_receipt(self):
        ch._atomic(self.response, {**self.receipt, "state": "read"})
        self.assert_no_wake(ch.channel_prior(self.root, "letter", CHAT, client="claude"))

    def test_C2_delayed_first_dispatch(self):
        self.now = stamp(121)
        self.read_at = stamp(122)
        self.assert_no_wake(self.post(done=122))

    def test_C2_late_receipt(self):
        self.read_at = stamp(121.001)
        self.assert_no_wake(self.post(tool="receipt", done=121.001))

    def test_C2_boundaries_and_bad_clocks(self):
        self.assertTrue(ch._timely(stamp(0), stamp(120), stamp(240), stamp(240), stamp(241)))
        for bad in (stamp(-1), stamp(121), "bad", None, "2026-01-01T00:00:00"):
            self.assertFalse(ch._timely(stamp(0), bad, stamp(121), stamp(121), stamp(122)))
        self.assertFalse(ch._timely(stamp(0), stamp(1), stamp(0), stamp(2), stamp(3)))
        self.assertFalse(ch._timely(stamp(0), stamp(1), stamp(2), stamp(2), stamp(1)))


if __name__ == "__main__":
    unittest.main()

