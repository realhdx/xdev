"""Delivery-mode contracts for replies and groups, using a temporary mailbox and a simulated host."""
import argparse
import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.adapters import caller_context, inprocess_cli
from src.cli import contact, main
from src.runtime import correspondence, messages

DEVICE = "station"
A = ("codex", "11111111-1111-4111-8111-111111111111")          # 双模式：send_now / queue
B = ("codex", "22222222-2222-4222-8222-222222222222")          # 双模式
C = ("codex", "66666666-6666-4666-8666-666666666666")          # 双模式，讨论组第三方
OPENCODE = ("opencode", "ses_g12peer")                          # 双模式，另有 steer
AGY = ("antigravity", "33333333-3333-4333-8333-333333333333")  # 仅队列
WB = ("workbuddy", "44444444-4444-4444-8444-444444444444")     # 仅队列
CHANNEL = ("claude-channel", "55555555-5555-4555-8555-555555555555")  # 仅队列，official_mcp_channel

# 各适配器在其接纳规则下会被认作“已接纳”的桩回执。只用于让结果读起来像真的。
_ACKS = {
    ("codex", "send_now"): {"ok": True, "status": "admitted", "delivery_mode": "send_now",
                            "admission_evidence": "native_send_now_accepted"},
    ("codex", "queue"): {"ok": True, "status": "queued"},
    ("opencode", "send_now"): {"ok": True, "status": "admitted", "delivery_mode": "steer",
                               "admission": {"accepted": True}},
    ("opencode", "queue"): {"ok": True, "status": "admitted", "delivery_mode": "queue",
                            "admission": {"accepted": True}},
    ("antigravity", "queue"): {"ok": True, "status": "admitted", "admission_evidence": "native_original_session_notice",
                               "native_write_confirmed": True, "delivery_scope": "original_session"},
    ("workbuddy", "queue"): {"ok": True, "status": "queued"},
    ("claude-channel", "queue"): {"ok": True, "status": "already_admitted",
                                  "admission_evidence": "official_channel_receipt_tool",
                                  "read_status": "explicit_native_tool_receipt"},
}

def _endpoint(chat, **extra):
    return {"device": DEVICE, "client": chat[0], "session": chat[1], **extra}

class ReplyDeliveryModeSamples(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="xdev-g12-")))
        (self.root / "config.json").write_text(json.dumps({"device": DEVICE}), encoding="utf-8")
        self.native = {}

        def fake_notify(root, notice):
            # 收件侧按存下的 recipient_endpoint.delivery 选模式（session_relay.notify_local）。
            # 桩函数读同一字段，记录这封信实际以哪种模式交给原生适配器。
            stored = messages.handle(root, "wait", {"id": notice["id"], "timeout": 0})["message"] or {}
            mode = "queue" if (stored.get("recipient_endpoint") or {}).get("delivery") == "queue" else "send_now"
            self.native[notice["id"]] = {"client": notice["client"], "session": notice["session"], "mode": mode,
                                         "force_queue": notice.get("force_queue", False),
                                         "steer": notice.get("steer", False)}
            return dict(_ACKS.get((notice["client"], mode), {"ok": True, "status": "queued"}))

        self.notify = self.enterContext(patch("src.adapters.sessions.notify", side_effect=fake_notify))
        self.enterContext(patch("src.adapters.sessions.discover", return_value={"status": "ready"}))
        # 桩回执都不是拒绝，不会登记补唤；这里再兜底，确保不启动后台进程或计划任务。
        self.enterContext(patch("src.runtime.wake_worker.ensure", return_value="no_work"))
        self.enterContext(patch("src.runtime.transport.home", return_value=self.root))
        self.enterContext(caller_context.bind(None))

    # ---- 工具 ----
    def cli(self, *argv):
        return inprocess_cli.invoke(list(argv), root=self.root)

    def send(self, sender, recipient, *extra, id):
        return self.cli("msg", "send", "--to", DEVICE, "--client", recipient[0], "--session", recipient[1],
                        "--from-client", sender[0], "--from-session", sender[1], "--id", id,
                        "--text", "Sample " + id, *extra)

    def reply(self, replier, message_id, *extra, id):
        return self.cli("msg", "reply", message_id, "--text", "Reply " + id, "--id", id,
                        "--from-client", replier[0], "--from-session", replier[1], *extra)

    def stored(self, identifier):
        return messages.handle(self.root, "wait", {"id": identifier, "timeout": 0})["message"]

    def native_mode(self, identifier):
        return (self.native.get(identifier) or {}).get("mode")

    def deliver_legacy(self, identifier, *, version=1, author=None, reply_endpoint=None, recipient_endpoint=None):
        """旧信：按旧版原样写入的信封，回址里没有投递模式字段（或旧版当时存下的字段）。

        version=1 是早期无身份字段的信封；version=2 模仿 1.1.2 已经写进收件箱的信。
        """
        payload = {"id": identifier, "from": DEVICE, "to": DEVICE, "text": "legacy " + identifier}
        if version == 2:
            payload.update(envelope_version=2, sender_endpoint=_endpoint(author), sender_identity_source="explicit",
                           recipient_identity={k: v for k, v in recipient_endpoint.items() if k != "delivery"},
                           subject="legacy " + identifier)
        if reply_endpoint is not None:
            payload["reply_endpoint"] = reply_endpoint
        if recipient_endpoint is not None:
            payload["recipient_endpoint"] = recipient_endpoint
        stored = messages.handle(self.root, "deliver", payload)
        self.assertEqual(stored["status"], "received")
        self.assertEqual(stored["message"]["envelope_version"], version)
        return stored

    def assert_refused_before_inbox(self, result):
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["inbox_status"], "not_attempted", result)
        self.assertEqual(result["error_code"], "DELIVERY_MODE_UNSUPPORTED", result)
        self.assertIsNone(self.native_mode(result["id"]))

    def assert_delivered(self, result, mode):
        self.assertEqual(result.get("inbox_status"), "received", result)
        self.assertEqual(result.get("requested_delivery_mode"), mode, result)
        self.assertEqual(self.native_mode(result["id"]), mode)

    def assert_return_route_settled(self, sent, reply_back):
        self.assertTrue(sent["ok"], sent)
        self.assertEqual(sent.get("return_delivery_mode"), "queue")
        self.assertEqual(self.stored(sent["id"])["reply_endpoint"].get("delivery"), "queue")
        self.assert_delivered(reply_back(), "queue")

    # ---- S1 双模式 → 仅队列：首信与默认 reply ----
    def test_missing_author_and_callback_give_one_actionable_error(self):
        args = ("msg", "send", "--to", DEVICE, "--client", B[0], "--session", B[1],
                "--text", "hello", "--id", "hints-initial")
        result = self.cli(*args)
        self.assertEqual(result["error_code"], "RETURN_ENDPOINT_REQUIRED")
        for word in ("msg whoami", "--from-client", "--from-session", "--return-client", "--return-session"):
            self.assertIn(word, result["error_message"])
        self.assertIn("本聊天", result["hint_zh"])
        self.assertEqual(result["inbox_status"], "not_attempted")
        self.assertIsNone(self.stored("hints-initial"))

        for route in (("--one-way",), ("--wait-reply", "0")):
            failure = self.cli(*args, *route)
            self.assertEqual(failure["error_code"], "SENDER_SESSION_REQUIRED")
            self.assertIn("msg whoami", failure["error_message"])
        self.assertIsNone(self.stored("hints-initial"))

        delivered = self.cli(*args, "--from-client", A[0], "--from-session", A[1],
                             "--return-client", A[0], "--return-session", A[1])
        self.assert_delivered(delivered, "send_now")
        self.assertNotIn("hint_zh", delivered)

    def test_unbound_return_queue_explains_callback_direction(self):
        args = ("msg", "send", "--to", DEVICE, "--client", B[0], "--session", B[1],
                "--from-client", "other", "--from-session", "own",
                "--text", "hello", "--id", "hints-return")
        result = self.cli(*args, "--return-queue")
        self.assertIn("--return-queue", result["error_message"])
        self.assertIn("--return-session", result["error_message"])
        self.assertIn("后续回信", result["error_message"])
        self.assertIsNone(self.stored("hints-return"))

    def test_reply_source_id_survives_a_valid_return_queue_option(self):
        result = self.cli("msg", "reply", "missing-original", "--text", "hello",
                          "--id", "fresh-reply", "--return-queue")
        self.assertEqual(result["error_code"], "REPLY_SOURCE_NOT_FOUND")
        self.assertEqual(result["source_message_id"], "missing-original")
        self.assertEqual(result["id"], "fresh-reply")
        self.assertIn("msg reply", result["error_message"])
        self.assertIn("原信编号", result["hint_zh"])
        self.assertEqual(result["inbox_status"], "not_attempted")

    def test_identity_guidance_recovers_same_original_without_changing_recipient(self):
        self.deliver_legacy("hints-original", version=2, author=A,
                            reply_endpoint=_endpoint(A), recipient_endpoint=_endpoint(B))
        args = ("msg", "reply", "hints-original", "--text", "hello", "--id", "hints-reply")
        required = self.cli(*args)
        mismatch = self.cli(*args, "--from-client", C[0], "--from-session", C[1])
        for error, code in ((required, "REPLY_SENDER_REQUIRED"), (mismatch, "REPLY_SENDER_MISMATCH")):
            self.assertEqual(error["error_code"], code)
            self.assertEqual(error["source_message_id"], "hints-original")
            self.assertEqual(error["inbox_status"], "not_attempted")
            self.assertIn("msg whoami", error["error_message"])
            self.assertIn("身份", error["hint_zh"])
        self.assertNotIn("--from-", mismatch["error_message"])
        self.assertIsNone(self.stored("hints-reply"))
        delivered = self.cli(*args, "--from-client", B[0], "--from-session", B[1], "--return-queue")
        self.assert_delivered(delivered, "send_now")
        stored = self.stored("hints-reply")
        self.assertEqual(stored["reply_to"], "hints-original")
        self.assertEqual(stored["reply_endpoint"]["delivery"], "queue")
        self.assertEqual(stored["recipient_endpoint"]["session"], A[1])

    def test_s1_first_letter_to_queue_only_needs_explicit_queue(self):
        for chat in (AGY, WB):
            with self.subTest(recipient=chat[0]):
                self.assert_refused_before_inbox(self.send(A, chat, id="s1-0-" + chat[0]))

    def test_s1_queue_only_recipient_keeps_queue_return_after_default_reply(self):
        for chat in (AGY, WB):
            tag = chat[0][:3]
            with self.subTest(recipient=chat[0]):
                self.assert_delivered(self.send(A, chat, "--queue", id=f"s1-{tag}-1"), "queue")
                letter = self.stored(f"s1-{tag}-1")
                self.assertEqual(letter["recipient_endpoint"], _endpoint(chat, delivery="queue"))
                self.assertEqual(letter["reply_endpoint"], _endpoint(A))
                # 回到谁：仅队列聊天的默认 reply 立即送达双模式作者。
                self.assert_delivered(self.reply(chat, f"s1-{tag}-1", id=f"s1-{tag}-2"), "send_now")
                self.assertEqual(self.stored(f"s1-{tag}-2")["reply_endpoint"], _endpoint(chat, delivery="queue"))
                self.assert_delivered(self.reply(A, f"s1-{tag}-2", id=f"s1-{tag}-3"), "queue")

    # ---- S2 仅队列 → 双模式 ----

    def test_s2_channel_sender_gets_queue_return_automatically(self):
        self.assert_delivered(self.send(CHANNEL, A, id="s2-ch-1"), "send_now")
        self.assertEqual(self.stored("s2-ch-1")["reply_endpoint"], _endpoint(CHANNEL, delivery="queue"))
        self.assert_delivered(self.reply(A, "s2-ch-1", id="s2-ch-2"), "queue")

    def test_s2_explicit_return_queue_by_queue_only_sender(self):
        for chat in (AGY, WB):
            tag = chat[0][:3]
            with self.subTest(sender=chat[0]):
                self.assert_delivered(self.send(chat, A, "--return-queue", id=f"s2q-{tag}-1"), "send_now")
                self.assertEqual(self.stored(f"s2q-{tag}-1")["reply_endpoint"], _endpoint(chat, delivery="queue"))
                self.assert_delivered(self.reply(A, f"s2q-{tag}-1", id=f"s2q-{tag}-2"), "queue")

    def bound_channel_reply(self, original, *flags, session=CHANNEL[1], text="channel reply"):
        from src.adapters import official_channel
        with patch.object(official_channel, "_own_host", return_value=None):
            channel = official_channel.Channel(self.root, "claude")
        with patch.object(channel, "binding", return_value={"session": session}):
            return asyncio.run(channel.tool("xdev_channel_msg", {"action": "reply",
                               "arguments": [original, "--text", text, *flags]}))

    def test_channel_reply_to_physical_address_keeps_next_round_on_channel(self):
        self.send(A, ("claude", CHANNEL[1]), "--queue", "--return-queue", id="channel-in")
        first = self.bound_channel_reply("channel-in")
        self.assert_delivered(first, "queue")
        callback = self.stored(first["id"])["reply_endpoint"]
        self.assertEqual(callback, _endpoint(CHANNEL, delivery="queue"))
        self.assertEqual(self.stored(first["id"])["sender_endpoint"], _endpoint(("claude", CHANNEL[1])))
        next_round = self.reply(A, first["id"], id="next-round")
        self.assert_delivered(next_round, "queue")
        self.assertEqual(self.native["next-round"]["client"], "claude-channel")
        count = self.notify.call_count
        retry = self.bound_channel_reply("channel-in")
        self.assertEqual(retry["id"], first["id"])
        self.assertEqual(retry["inbox_status"], "duplicate")
        self.assertEqual(self.notify.call_count, count)

    def test_channel_reply_preserves_explicit_return_one_way_and_recipient_identity(self):
        self.send(A, ("claude", CHANNEL[1]), "--queue", id="choose-in")
        third = self.bound_channel_reply("choose-in", "--return-client", C[0], "--return-session", C[1],
                                         "--id", "third-return")
        self.assert_delivered(third, "send_now")
        self.assertEqual(self.stored("third-return")["reply_endpoint"], _endpoint(C))
        one_way = self.bound_channel_reply("choose-in", "--one-way", "--id", "no-return")
        self.assert_delivered(one_way, "send_now")
        self.assertIsNone(self.stored("no-return")["reply_endpoint"])
        wrong = self.bound_channel_reply("choose-in", "--id", "wrong-identity", session=C[1])
        self.assertEqual(wrong["error_code"], "REPLY_SENDER_MISMATCH")
        self.assertIsNone(self.stored("wrong-identity"))

    def test_old_physical_channel_reply_replays_only_the_saved_callback(self):
        for mode in ((), ("--return-queue",)):
            ident = "historical-" + str(len(mode))
            physical = ("claude", CHANNEL[1])
            self.send(A, physical, "--queue", id=ident)
            old = self.bound_channel_reply(ident, "--return-client", physical[0], "--return-session", physical[1], *mode)
            stored = self.stored(old["id"])
            self.assertEqual(stored["reply_endpoint"], _endpoint(physical, **({"delivery": "queue"} if mode else {})))
            count = self.notify.call_count
            retried = self.bound_channel_reply(ident, *mode)
            self.assertEqual(retried["id"], old["id"])
            self.assertEqual(retried["inbox_status"], "duplicate")
            self.assertEqual(self.stored(old["id"]), stored)
            self.assertEqual(self.notify.call_count, count)

    def test_changed_return_with_same_automatic_reply_id_is_actionable_without_wake(self):
        self.send(A, ("claude", CHANNEL[1]), "--queue", id="change-return")
        sent = self.bound_channel_reply("change-return")
        before = self.stored(sent["id"])
        count = self.notify.call_count
        conflict = self.bound_channel_reply("change-return", "--one-way")
        self.assertFalse(conflict["ok"])
        self.assertEqual(conflict["id"], sent["id"])
        self.assertIn("msg status " + sent["id"], conflict["error_message"])
        self.assertIn("--id", conflict["error_message"])
        self.assertEqual(self.stored(sent["id"]), before)
        self.assertEqual(self.notify.call_count, count)

    def test_prior_duplicate_or_read_cannot_hide_a_rejected_reply_change(self):
        self.send(A, ("claude", CHANNEL[1]), "--queue", id="retry-in")
        self.notify.side_effect = None
        self.notify.return_value = {"ok": False, "status": "requires_activation", "send_attempted": False}
        sent = self.bound_channel_reply("retry-in")
        identifier = sent["id"]
        for read in (False, True):
            if read:
                result = self.cli("msg", "read", identifier, "--as-client", A[0], "--as-session", A[1])
                self.assertTrue(result["ok"], result)
            good = self.bound_channel_reply("retry-in")
            self.assertTrue(good["ok"], good)
            self.assertEqual(good["inbox_status"], "duplicate")
            self.assertEqual(good["status"], "read" if read else "pending_wake")
            wakes = self.notify.call_count
            stored = self.stored(identifier)
            for flags in (("--one-way",), ("--return-client", "claude", "--return-session", CHANNEL[1])):
                with self.subTest(read=read, flags=flags):
                    failed = self.bound_channel_reply("retry-in", *flags)
                    self.assertFalse(failed["ok"], failed)
                    self.assertEqual((failed["id"], failed["status"], failed["error_code"]),
                                     (identifier, "letter_id_conflict", "MESSAGE_ID_CONFLICT"))
                    self.assertIn("msg status " + identifier, failed["error_message"])
                    self.assertIn("--id", failed["error_message"])
                    self.assertNotIn("recipient_wake", failed)
                    self.assertEqual(self.stored(identifier), stored)
                    self.assertEqual(self.notify.call_count, wakes)

    def test_remote_reply_revalidates_envelope_before_reusing_carrier_receipt(self):
        (self.root / "config.json").write_text(json.dumps({"device": DEVICE, "peers": {"peer": {}}}))
        sender = {**_endpoint(A), "device": "peer"}
        target = _endpoint(("claude", CHANNEL[1]))
        messages.handle(self.root, "deliver", {"id": "remote-in", "from": "peer", "to": DEVICE, "text": "Question",
                        "sender_endpoint": sender, "sender_identity_source": "explicit", "reply_endpoint": sender,
                        "recipient_endpoint": {**target, "delivery": "queue"}, "recipient_identity": target,
                        "envelope_version": 2})
        with patch("src.runtime.github_mail.publish", return_value={"ok": True, "status": "queue_acknowledged"}) as publish, \
                patch.object(contact, "observe", return_value={}), \
                patch.object(contact, "status_checks", return_value=(None, None)):
            sent = self.bound_channel_reply("remote-in", "--transport", "github")
            self.assertTrue(sent["ok"], sent)
            duplicate = self.bound_channel_reply("remote-in", "--transport", "github")
            self.assertTrue(duplicate["route_reused"], duplicate)
            for option in (("--one-way",), ("--return-client", "claude", "--return-session", CHANNEL[1])):
                failure = self.bound_channel_reply("remote-in", "--transport", "github", *option)
                self.assertEqual((failure["ok"], failure["id"], failure["error_code"]),
                                 (False, sent["id"], "MESSAGE_ID_CONFLICT"))
                self.assertEqual(failure["inbox_status"], "not_attempted")
                self.assertIn("msg status " + sent["id"], failure["error_message"])
            self.assertTrue(self.bound_channel_reply("remote-in", "--transport", "github")["route_reused"])
            publish.assert_called_once()

    def test_conflict_notice_never_echoes_an_invalid_identifier(self):
        for kind in ("content", "intent", "outgoing"):
            text = str(messages.conflicting_letter_id("private/path", kind))
            self.assertIn("msg status <original-id>", text)
            self.assertNotIn("private/path", text)

    def test_definite_rejection_from_older_receiver_keeps_its_failed_state(self):
        self.send(A, ("claude", CHANNEL[1]), "--queue", id="old-receiver-in")
        first = self.bound_channel_reply("old-receiver-in")
        self.assertTrue(self.bound_channel_reply("old-receiver-in")["ok"])
        wakes = self.notify.call_count
        with patch.object(main, "_error", return_value={"ok": False, "error_code": "ValueError",
                                                        "error_message": "The recipient rejected this letter."}):
            failed = self.bound_channel_reply("old-receiver-in", "--one-way")
        self.assertFalse(failed["ok"])
        self.assertEqual((failed["id"], failed["status"], failed["delivery"]["state"]),
                         (first["id"], "inbox_failed", "failed"))
        self.assertEqual(self.notify.call_count, wakes)

    def test_receiver_rejection_survives_cached_route_and_preserves_original(self):
        peer = self.root / "peer"
        peer.mkdir()
        (peer / "config.json").write_text(json.dumps({"device": "peer", "peers": {DEVICE: {}}}))
        (self.root / "config.json").write_text(json.dumps({"device": DEVICE, "peers": {"peer": {}}}))
        identifier = "previous-reply"
        messages.handle(peer, "deliver", {"id": identifier, "from": DEVICE, "to": "peer", "text": "Old letter"})

        def peer_request(target, frame, timeout, **kwargs):
            self.assertEqual((target, frame["service"], frame["action"]), ("peer", "msg", "deliver"))
            try:
                return main._request(peer, "msg", "deliver", frame["payload"])
            except messages.MessageIdConflict as exc:
                return main._error(exc)

        with patch("src.runtime.transport.peer_request", side_effect=peer_request) as rpc, \
                patch.object(contact, "observe", return_value={}):
            for cached in (False, True):
                failed = self.cli("msg", "send", "--to", "peer", "--client", A[0], "--session", A[1],
                                  "--from-client", B[0], "--from-session", B[1], "--text", "Changed",
                                  "--transport", "direct", "--id", identifier)
                self.assertFalse(failed["ok"], failed)
                self.assertEqual(failed["id"], identifier)
                self.assertEqual(failed["error_code"], "MESSAGE_ID_CONFLICT")
                self.assertEqual(failed["delivery"]["state"], "failed")
                self.assertEqual(failed.get("route_reused", False), cached)
                self.assertIn("msg status " + identifier, failed["error_message"])
            rpc.assert_called_once()
            self.notify.assert_not_called()
        self.assertEqual(messages.handle(peer, "wait", {"id": identifier, "timeout": 0})["message"]["text"], "Old letter")

    def test_changed_group_reply_return_keeps_existing_per_recipient_copies(self):
        sent = self.send(A, ("claude", CHANNEL[1]), "--queue", "--also", DEVICE, C[0], C[1], id="group-in")
        original = next(copy["id"] for copy in sent["deliveries"] if copy["session"] == CHANNEL[1])
        reply = self.bound_channel_reply(original, "--audience", "all")
        copies = {item["id"]: self.stored(item["id"]) for item in reply["deliveries"]}
        self.assertEqual(len(copies), 2)
        self.assertTrue(all(c["reply_endpoint"] == _endpoint(CHANNEL, delivery="queue") for c in copies.values()))
        count = self.notify.call_count
        retry = self.bound_channel_reply(original, "--audience", "all")
        self.assertEqual({item["id"] for item in retry["deliveries"]}, set(copies))
        conflict = self.bound_channel_reply(original, "--audience", "all", "--one-way")
        self.assertFalse(conflict["ok"])
        self.assertIn("per-recipient copy IDs", conflict["error_message"])
        self.assertIn("--id", conflict["error_message"])
        self.assertEqual(self.notify.call_count, count)
        self.assertEqual({key: self.stored(key) for key in copies}, copies)

    def test_s2_antigravity_return_route_is_settled_when_established(self):
        sent = self.send(AGY, A, id="s2x-agy-1")
        self.assert_return_route_settled(sent, lambda: self.reply(A, "s2x-agy-1", id="s2x-agy-2"))

    def test_s2_workbuddy_return_route_is_settled_when_established(self):
        sent = self.send(WB, A, id="s2x-wor-1")
        self.assert_return_route_settled(sent, lambda: self.reply(A, "s2x-wor-1", id="s2x-wor-2"))

    # ---- S3 双模式之间：某一封用了 --queue 之后的连续 reply ----
    def _queued_first_letter_chain(self, prefix, recipient=B):
        self.assert_delivered(self.send(A, recipient, "--queue", id=f"{prefix}-1"), "queue")
        self.assertEqual(self.stored(f"{prefix}-1")["recipient_endpoint"], _endpoint(recipient, delivery="queue"))
        self.assert_delivered(self.reply(recipient, f"{prefix}-1", id=f"{prefix}-2"), "send_now")

    def test_s3_steer_reply_to_opencode_resets_the_chain(self):
        self._queued_first_letter_chain("s3o", recipient=OPENCODE)
        self.assert_delivered(self.reply(A, "s3o-2", "--steer", id="s3o-3"), "send_now")
        self.assertNotIn("delivery", self.stored("s3o-3")["recipient_endpoint"])

    def test_s3_queue_choice_stays_with_its_own_letter(self):
        self._queued_first_letter_chain("s3x")
        self.assertEqual(self.stored("s3x-2")["reply_endpoint"], _endpoint(B))
        self.assert_delivered(self.reply(A, "s3x-2", id="s3x-3"), "send_now")
        self.assert_delivered(self.reply(B, "s3x-3", id="s3x-4"), "send_now")
        self.assert_delivered(self.reply(A, "s3x-4", id="s3x-5"), "send_now")

    def test_s3_queue_on_a_reply_does_not_lock_the_other_side(self):
        self.assert_delivered(self.send(A, B, id="s3y-1"), "send_now")
        self.assert_delivered(self.reply(B, "s3y-1", "--queue", id="s3y-2"), "queue")
        self.assert_delivered(self.reply(A, "s3y-2", id="s3y-3"), "send_now")
        self.assertEqual(self.stored("s3y-3")["reply_endpoint"], _endpoint(A))
        self.assert_delivered(self.reply(B, "s3y-3", id="s3y-4"), "send_now")

    # ---- S4 显式 --return-* 回址 ----

    def test_s4_explicit_return_queue_choices_are_kept(self):
        # 仅队列主人明确选了排队。
        self.assert_delivered(self.send(A, B, "--return-client", AGY[0], "--return-session", AGY[1],
                                        "--return-queue", id="s4b-1"), "send_now")
        self.assertEqual(self.stored("s4b-1")["reply_endpoint"], _endpoint(AGY, delivery="queue"))
        self.assert_delivered(self.reply(B, "s4b-1", id="s4b-2"), "queue")
        # 双模式主人明确要求延后回信，同样沿用；回信方自己的回址不受影响。
        self.assert_delivered(self.send(A, B, "--return-client", A[0], "--return-session", A[1],
                                        "--return-queue", id="s4c-1"), "send_now")
        self.assertEqual(self.stored("s4c-1")["reply_endpoint"], _endpoint(A, delivery="queue"))
        self.assert_delivered(self.reply(B, "s4c-1", id="s4c-2"), "queue")
        self.assertEqual(self.stored("s4c-2")["reply_endpoint"], _endpoint(B))

    def test_s4_explicit_queue_only_return_is_settled_when_established(self):
        sent = self.send(A, B, "--return-client", AGY[0], "--return-session", AGY[1], id="s4x-1")
        self.assert_return_route_settled(sent, lambda: self.reply(B, "s4x-1", id="s4x-2"))

    def test_s4_explicit_channel_return_is_settled_when_established(self):
        sent = self.send(A, B, "--return-client", CHANNEL[0], "--return-session", CHANNEL[1], id="s4y-1")
        self.assert_return_route_settled(sent, lambda: self.reply(B, "s4y-1", id="s4y-2"))

    def test_s4_explicit_return_queue_wins_over_inherited_route(self):
        # 〔推断〕“已经明确选择的回址要继续可用”应覆盖回信方自己给出的 --return-queue。
        self.assert_delivered(self.send(A, B, id="s4z-1"), "send_now")
        sent = self.cli("msg", "send", "--reply-to", "s4z-1", "--return-queue", "--id", "s4z-2",
                        "--text", "Explicit return queue", "--from-client", B[0], "--from-session", B[1])
        self.assert_delivered(sent, "send_now")
        self.assertEqual(self.stored("s4z-2")["reply_endpoint"], _endpoint(B, delivery="queue"))
        self.assert_delivered(self.reply(A, "s4z-2", id="s4z-3"), "queue")

    # ---- S5 旧信 ----
    def test_s5_legacy_dual_return_without_mode_replies_now(self):
        self.deliver_legacy("s5a-1", reply_endpoint=_endpoint(A), recipient_endpoint=_endpoint(B))
        self.assert_delivered(self.reply(B, "s5a-1", id="s5a-2"), "send_now")
        self.assertEqual(self.stored("s5a-2")["reply_endpoint"], _endpoint(B))

    def test_s5_legacy_stored_queue_return_keeps_queue(self):
        # 存下的 delivery=queue 无法区分是主人明确选择，还是 1.1.2 继承来的；按存下的执行。
        for version in (1, 2):
            with self.subTest(version=version):
                identifier = f"s5c-v{version}-1"
                self.deliver_legacy(identifier, version=version, author=A,
                                    reply_endpoint=_endpoint(A, delivery="queue"), recipient_endpoint=_endpoint(B))
                self.assert_delivered(self.reply(B, identifier, id=f"s5c-v{version}-2"), "queue")

    def test_legacy_queue_only_callback_requires_choice_before_inbox(self):
        for version in (1, 2):
            with self.subTest(version=version):
                identifier = f"s5b-v{version}-1"
                reply_id = f"s5b-v{version}-2"
                self.deliver_legacy(identifier, version=version, author=AGY,
                                    reply_endpoint=_endpoint(AGY), recipient_endpoint=_endpoint(B))
                original = self.stored(identifier)
                result = self.reply(B, identifier, id=reply_id)
                self.assert_refused_before_inbox(result)
                self.assertEqual(result["follow_up"]["reuse_id"], reply_id)
                self.assertEqual(result["follow_up"]["retry_args_prefix"],
                                 ["msg", "reply", identifier, "--queue", "--id", reply_id])
                self.assertIsNone(self.stored(reply_id))
                self.assertEqual(self.stored(identifier), original)
                retry = self.reply(B, identifier, "--queue", id=reply_id)
                self.assert_delivered(retry, "queue")
                self.assertEqual(retry["id"], reply_id)
                self.assertEqual(self.stored(identifier), original)

    def test_unsent_guidance_uses_local_repair_options(self):
        args = argparse.Namespace(action="send", reply_to="parent")
        for code in ("DELIVERY_MODE_UNSUPPORTED", "OTHER_ERROR", "unstructured reason text"):
            with self.subTest(code=code):
                result = {"id": "reply-id", "delivery": {"state": "failed"},
                          "inbox_status": "not_attempted", "client": AGY[0], "error_code": code,
                          "error_message": "free-form detail", "next_action": "external suggestion",
                          "retry_args_prefix": ["external arguments"]}
                contact.guide(result, args)
                guide = result["follow_up"]
                self.assertNotIn("external", json.dumps(guide))
                self.assertNotIn("free-form detail", guide["next"])
                if code == "DELIVERY_MODE_UNSUPPORTED":
                    self.assertEqual(guide["retry_args_prefix"], ["msg", "reply", "parent", "--queue", "--id", "reply-id"])
                else:
                    self.assertNotIn("retry_args_prefix", guide)
                    self.assertEqual(guide["reason"], "OTHER_ERROR" if code == "OTHER_ERROR" else "not_submitted")

    def test_s5_legacy_queue_only_return_explicit_queue_reply(self):
        for version in (1, 2):
            with self.subTest(version=version):
                identifier = f"s5q-v{version}-1"
                self.deliver_legacy(identifier, version=version, author=AGY,
                                    reply_endpoint=_endpoint(AGY), recipient_endpoint=_endpoint(B))
                self.assert_delivered(self.reply(B, identifier, "--queue", id=f"s5q-v{version}-2"), "queue")

    def test_s5_legacy_letter_bound_later_with_msg_bind(self):
        for tag, extra, mode in (("now", (), "send_now"), ("queue", ("--return-queue",), "queue")):
            with self.subTest(bind=tag):
                identifier = f"s5d-{tag}-1"
                self.deliver_legacy(identifier)
                bound = self.cli("msg", "bind", identifier, "--return-host", DEVICE, "--return-client", A[0],
                                 "--return-session", A[1], "--client", B[0], "--session", B[1], *extra)
                self.assertEqual(bound["status"], "bound", bound)
                self.assertEqual(self.stored(identifier)["reply_endpoint_source"], "explicit_local_annotation")
                self.assert_delivered(self.reply(B, identifier, id=f"s5d-{tag}-2"), mode)

    def test_s5_released_peers_reject_new_fields_inside_addresses(self):
        # 兼容约束：1.1.2 收件时，回址里多一个字段或信封多一个字段，整封信都会被拒（messages.py:150-152、355-358）。
        with self.assertRaisesRegex(ValueError, "an endpoint has only"):
            messages.normalize_reply_endpoint(_endpoint(B, delivery="queue", delivery_source="explicit"))
        with self.assertRaisesRegex(ValueError, "unknown message envelope fields"):
            messages.handle(self.root, "deliver", {"id": "s5e-1", "from": DEVICE, "to": DEVICE, "text": "x",
                                                   "return_delivery": "queue"})

    # ---- S6 --wait-reply 的工具回调回址 ----
    def test_s6_tool_result_reply_goes_to_inbox_without_mode_choice(self):
        sent = self.send(A, B, "--wait-reply", "0", "--queue", id="s6-1")
        self.assertEqual(sent["reply_wait"]["status"], "timeout", sent)
        self.assertEqual(self.native_mode("s6-1"), "queue")
        letter = self.stored("s6-1")
        self.assertEqual(letter["reply_endpoint"], {"device": DEVICE, "channel": "tool_result", "request_id": "s6-1"})
        self.assertEqual(letter["recipient_endpoint"], _endpoint(B, delivery="queue"))
        # 回到谁：回信只入发件设备信箱，不唤醒；回信方不能再选投递模式。
        back = self.reply(B, "s6-1", id="s6-2")
        self.assertEqual((back["inbox_status"], back.get("return_channel")), ("received", "tool_result"), back)
        self.assertIsNone(self.native_mode("s6-2"))
        flagged = self.reply(B, "s6-1", "--queue", id="s6-2q")
        self.assertEqual(flagged["error_code"], "ValueError")
        self.assertIn("original tool call", flagged["error_message"])

    def test_s6_tool_result_reply_from_queue_only_chat_keeps_queue(self):
        self.assert_delivered(self.send(A, AGY, "--wait-reply", "0", "--queue", id="s6g-1"), "queue")
        back = self.reply(AGY, "s6g-1", id="s6g-2")
        self.assertEqual(back.get("return_channel"), "tool_result", back)
        self.assertEqual(self.stored("s6g-2")["reply_endpoint"], _endpoint(AGY, delivery="queue"))
        self.assert_delivered(self.reply(A, "s6g-2", id="s6g-3"), "queue")

    def test_s6_tool_result_reply_does_not_carry_original_queue(self):
        self.send(A, B, "--wait-reply", "0", "--queue", id="s6x-1")
        self.reply(B, "s6x-1", id="s6x-2")
        self.assertEqual(self.stored("s6x-2")["reply_endpoint"], _endpoint(B))
        self.assert_delivered(self.reply(A, "s6x-2", id="s6x-3"), "send_now")

    def _discussion(self, prefix, third):
        sent = self.cli("msg", "send", "--to", DEVICE, "--client", B[0], "--session", B[1],
                        "--also", DEVICE, third[0], third[1], "--queue",
                        "--from-client", A[0], "--from-session", A[1], "--id", prefix + "-1", "--text", "Group")
        copies = {item["session"]: item for item in sent["deliveries"]}
        self.assertEqual({item["requested_delivery_mode"] for item in copies.values()}, {"queue"}, sent)
        b_copy = copies[B[1]]["id"]
        back = self.reply(B, b_copy, "--audience", "all", id=prefix + "-2")
        return self.stored(b_copy)["group"], {item["session"]: item for item in back["deliveries"]}

    def test_s7_queue_only_member_route_keeps_queue(self):
        group, replies = self._discussion("s7g", AGY)
        self.assertIn(_endpoint(AGY, delivery="queue"), group["routes"])
        self.assertEqual(replies[AGY[1]]["requested_delivery_mode"], "queue")

    def test_s7_discussion_reply_to_dual_member_is_not_queued(self):
        _, replies = self._discussion("s7x", C)
        self.assertEqual(replies[C[1]]["requested_delivery_mode"], "send_now")
        self.assertEqual(self.native_mode(replies[C[1]]["id"]), "send_now")

    def test_reply_can_choose_a_third_chat_and_its_return_mode(self):
        self.send(A, B, "--queue", id="explicit-1")
        back = self.reply(B, "explicit-1", "--return-client", C[0], "--return-session", C[1],
                          "--return-queue", id="explicit-2")
        self.assert_delivered(back, "send_now")
        self.assertEqual(self.stored("explicit-2")["reply_endpoint"], _endpoint(C, delivery="queue"))
        self.assert_delivered(self.reply(A, "explicit-2", id="explicit-3"), "queue")

    def test_one_way_reply_omits_the_new_callback_for_native_and_tool_returns(self):
        for suffix, options in (("native", ()), ("tool", ("--wait-reply", "0"))):
            first = "one-way-" + suffix
            self.send(A, B, *options, id=first)
            result = self.reply(B, first, "--one-way", id=first + "-reply")
            self.assertTrue(result["ok"], result)
            self.assertIsNone(self.stored(first + "-reply")["reply_endpoint"])

    def test_receipts_validate_incompatible_return_options_before_delivery(self):
        self.send(A, B, id="read-once")
        invalid = self.cli("msg", "send", "--kind", "receipt", "--reply-to", "read-once",
                           "--id", "invalid-receipt", "--from-client", B[0], "--from-session", B[1],
                           "--text", "Read.", "--wait-reply", "0")
        self.assertFalse(invalid["ok"], invalid)
        self.assertIsNone(self.stored("invalid-receipt"))

    def test_new_bind_for_a_queue_only_chat_sets_the_callback_mode(self):
        self.deliver_legacy("bind-queue")
        result = self.cli("msg", "bind", "bind-queue", "--return-host", DEVICE,
                          "--return-client", AGY[0], "--return-session", AGY[1],
                          "--client", B[0], "--session", B[1])
        self.assertEqual(result["status"], "bound", result)
        self.assert_delivered(self.reply(B, "bind-queue", id="bind-queue-reply"), "queue")

    def test_repeated_bind_preserves_a_legacy_queue_only_callback(self):
        self.deliver_legacy("old-bind", reply_endpoint=_endpoint(AGY), recipient_endpoint=_endpoint(B))
        argv = ["msg", "bind", "old-bind", "--return-host", DEVICE, "--return-client", AGY[0], "--return-session", AGY[1]]
        self.assertEqual(self.cli(*argv)["status"], "already_bound")
        self.assertFalse(self.cli(*argv, "--return-queue")["ok"])
        self.assertEqual(self.stored("old-bind")["reply_endpoint"], _endpoint(AGY))

    def test_third_party_callback_uses_its_descriptor(self):
        from src.adapters import sessions
        original = sessions.descriptor
        def descriptor(client):
            value = original(client)
            if client == "future-client":
                value["delivery_options"] = ["queue"]
                value["default_delivery"] = "unsupported_requires_binding"
            return value
        with patch.object(sessions, "descriptor", side_effect=descriptor):
            result = self.send(A, B, "--return-client", "future-client", "--return-session", "room", id="future")
            self.assertTrue(result["ok"], result)
            self.assertEqual(self.stored("future")["reply_endpoint"], _endpoint(("future-client", "room"), delivery="queue"))

    def test_no_queue_option_is_offered_for_an_immediate_only_receiver(self):
        from src.adapters import sessions
        original = sessions.descriptor
        def descriptor(client):
            value = original(client)
            if client == "immediate-only":
                value["delivery_options"] = ["send_now"]
                value["explicit_queue"] = False
            return value
        with patch.object(sessions, "descriptor", side_effect=descriptor):
            result = self.send(A, ("immediate-only", "room"), "--queue", id="unavailable-mode")
        self.assert_refused_before_inbox(result)
        self.assertNotIn("--queue", result["next_action"])
        self.assertNotIn("--queue", result["follow_up"]["next"])

    def test_replay_cannot_replace_an_explicit_third_chat_callback(self):
        self.send(A, B, "--queue", id="redirect-1")
        selected = ["--return-host", DEVICE, "--return-client", C[0], "--return-session", C[1]]
        self.assertTrue(self.reply(B, "redirect-1", *selected, id="redirect-2")["ok"])
        self.assertFalse(self.reply(B, "redirect-1", "--return-host", DEVICE, "--return-client", B[0],
                                    "--return-session", B[1], id="redirect-2")["ok"])
        self.assertEqual(self.stored("redirect-2")["reply_endpoint"], _endpoint(C))

    def test_retry_preserves_an_old_single_letters_callback(self):
        with patch.object(main, "_queue_only", return_value=False):
            self.assertTrue(self.send(AGY, B, id="old-single")["ok"])
        retry = self.send(AGY, B, id="old-single")
        self.assertTrue(retry["ok"], retry)
        self.assertEqual(self.stored("old-single")["reply_endpoint"], _endpoint(AGY))
        self.assertEqual(retry["reply_endpoint"], _endpoint(AGY))
        self.assertEqual(self.send(AGY, B, id="fresh-single")["reply_endpoint"], _endpoint(AGY, delivery="queue"))

    def test_remote_replay_requires_the_exact_envelope_digest(self):
        from src.runtime import outbox
        (self.root / "config.json").write_text(json.dumps({"device": DEVICE, "peers": {"peer": {}}}), encoding="utf-8")
        original = {"id": "old-outbound", "from": DEVICE, "to": "peer", "text": "first",
                    "sender_endpoint": _endpoint(AGY), "reply_endpoint": _endpoint(AGY)}
        outbox.remember(self.root, original)
        candidate = {**original, "reply_endpoint": _endpoint(AGY, delivery="queue")}
        self.assertTrue(outbox.matches_previous_callback(self.root, candidate, original["reply_endpoint"]))
        self.assertFalse(outbox.matches_previous_callback(self.root, {**candidate, "text": "changed"}, original["reply_endpoint"]))

    def assert_legacy_group_replay(self, operation, fingerprint, author, first, second, *options):
        # Seed the plan captured from 1.1.2 (bf9632c). Using today's fingerprint
        # for the fixture would also pass when compatibility with 1.1.2 breaks.
        correspondence.batch_state(self.root, _endpoint(author), operation, fingerprint)
        args = (author, first, "--also", DEVICE, *second, *options)
        initial = self.send(*args, id=operation)
        self.assertTrue(initial["ok"], initial)
        originals = {copy["session"]: copy for copy in initial["deliveries"]}
        self.assertEqual(set(originals), {first[1], second[1]})

        read = self.cli("msg", "read", originals[first[1]]["id"], "--as-client", first[0], "--as-session", first[1])
        self.assertTrue(read["ok"], read)
        # Distinct progress before replay: one read copy and one outstanding.
        self.assertNotEqual(originals[second[1]]["delivery"]["state"], "read")
        stored = {session: self.stored(copy["id"]) for session, copy in originals.items()}
        self.notify.reset_mock()
        retry = self.send(*args, id=operation)
        self.assertTrue(retry["ok"], retry)
        self.notify.assert_not_called()
        self.assertEqual(retry["group"], initial["group"])
        self.assertCountEqual((copy["session"] for copy in retry["deliveries"]), originals)
        for copy in retry["deliveries"]:
            session = copy["session"]
            with self.subTest(session=session):
                original = originals[session]
                expected = "read" if session == first[1] else original["delivery"]["state"]
                self.assertTrue(copy["previously_accepted"])
                self.assertEqual(copy["id"], original["id"])
                self.assertEqual(copy["requested_delivery_mode"], original["requested_delivery_mode"])
                self.assertEqual(copy["delivery"]["state"], expected)
                status = self.cli("msg", "status", copy["id"], "--as-client", author[0], "--as-session", author[1])
                self.assertEqual(status["delivery"]["state"], expected)
                self.assertEqual(self.stored(copy["id"]), stored[session])

    def test_s8_old_group_from_queue_only_author_reuses_each_copy(self):
        self.assert_legacy_group_replay(
            "s8a", "plan-f2f5edba4e820269a3856a5d36f2bb26b1c84b9a15783c64e1c45a72437764af", AGY, A, B)

    def test_s8_old_queued_group_from_dual_mode_author_reuses_each_copy(self):
        self.assert_legacy_group_replay(
            "s8b", "plan-290d79f1e5bf3450942ed97071a98cc045c16a96fbe75f27d1fbbb09e6cd55cb", A, B, C, "--queue")

    def test_partial_legacy_group_keeps_its_plan_and_accepted_copies(self):
        args = ["msg", "send", "--to", DEVICE, "--client", B[0], "--session", B[1], "--also", DEVICE, C[0], C[1],
                "--queue", "--return-queue", "--from-client", A[0], "--from-session", A[1], "--id", "legacy-group", "--text", "Review."]
        with patch.object(main, "_queue_only", return_value=True):
            initial = self.cli(*args)
        self.assertTrue(initial["ok"], initial)
        self.assertTrue(all(copy.get("return_delivery_mode") == "queue" for copy in initial["deliveries"]))
        copy_id = initial["deliveries"][0]["id"]
        with closing(sqlite3.connect(self.root / "state" / "discussion-sends.sqlite3")) as db, db:
            db.execute("DELETE FROM accepted WHERE letter=?", (copy_id,))
        retry = self.cli(*args)
        self.assertTrue(retry["ok"], retry)
        self.assertEqual(retry["group"], initial["group"])
        self.assertEqual(sum(bool(copy.get("previously_accepted")) for copy in retry["deliveries"]), 1)
        self.assertFalse(self.cli(*args[:-1], "Different body")["ok"])

    # ---- 帮助文字：两个参数并排解释 ----
    def _send_help(self):
        parser = main._parser()
        msg = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction)).choices["msg"]
        send = next(a for a in msg._actions if isinstance(a, argparse._SubParsersAction)).choices["send"]
        return {option: action.help for action in send._actions for option in action.option_strings}

    def test_help_each_flag_names_the_other(self):
        helps = self._send_help()
        self.assertIn("--return-queue", helps["--queue"])
        self.assertRegex(helps["--return-queue"], r"(?<![\w-])--queue\b")

if __name__ == "__main__":
    unittest.main()
