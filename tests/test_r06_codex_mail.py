"""Sender-clock and reply provenance regression cases. Synthetic mailboxes only."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.runtime import mail_contact as contact, messages


def stamp(seconds):
    return (datetime(2026, 1, 2, tzinfo=timezone.utc) + timedelta(seconds=seconds)).isoformat()


class SenderMailTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "config.json").write_text(json.dumps({"device": "station"}), encoding="utf-8")
        self.sender = {"device": "station", "client": "writer", "session": "a"}
        self.reader = {"device": "station", "client": "claude",
                       "session": "10000000-0000-4000-8000-000000000002"}
        self.original = {"id": "a", "kind": "message", "from": "station", "to": "station",
                         "text": "question", "sender_endpoint": self.sender, "recipient_identity": self.reader}

    def start(self, sec, envelope=None):
        with patch.object(contact, "now", return_value=stamp(sec)):
            return contact.before_send(self.root, envelope or self.original, None)

    def finish(self, sec, result, key="a"):
        with patch.object(contact, "now", return_value=stamp(sec)):
            return contact.after_send(self.root, key, result)

    def native(self, sec, *, duplicate=False, scope="current_turn", **native):
        result = {"transport": "local", "inbox_status": "duplicate" if duplicate else "received",
                  "session_accepted": scope != "unknown", "delivery_receipt": {"scope": scope},
                  "inbox_delivery": {"message": {"received_at": stamp(1)}},
                  "session_notification": {"ok": True, "status": "admitted", **native}}
        result["native_attempt"] = contact.native_attempt(result, stamp(sec), started_at=stamp(0))
        return result

    def test_immutable_lower_bound_and_first_admission_in_send_and_status(self):
        self.assertEqual(self.start(0), stamp(0))
        self.assertEqual(self.start(2), stamp(0))  # retry before first return
        first = self.finish(16, self.native(15))
        self.assertEqual(self.start(300), stamp(0))
        for retry in (self.native(301, duplicate=True), {**self.native(302), "route_reused": True},
                      self.native(303, repeat_suppressed=True), {"inbox_status": "failed"}):
            saved = self.finish(310, retry)
            self.assertEqual(saved, first)
            self.assertEqual(retry["native_attempt"], first["native_attempt"])
        row = contact.dispatch(self.root, "a", self.sender)
        attempt = row["submission"]["native_attempt"]
        self.assertEqual((attempt["transport"], attempt["started_at"], attempt["observed_at"]),
                         ("local", stamp(0), stamp(15)))
        self.assertEqual(row["submission_observed_at"], stamp(16))

    def test_duplicate_completed_first_cannot_hide_the_initial_return(self):
        self.start(0)
        self.finish(35, self.native(35, duplicate=True, repeat_suppressed=True))
        result = self.finish(40, self.native(40))
        self.assertNotIn("replayed", result["native_attempt"])
        self.assertEqual(result["native_attempt"]["started_at"], stamp(0))

    def test_initial_refusal_then_real_admission_does_not_restart_window(self):
        self.start(0)
        self.finish(4, self.native(4, scope="unknown", status="requires_activation", ok=False))
        self.assertEqual(self.start(299), stamp(0))
        late = self.native(300, duplicate=True)
        self.finish(301, late)
        attempt = late["native_attempt"]
        self.assertEqual((attempt["stage"], attempt["replayed"], attempt["started_at"]),
                         ("current_turn", True, stamp(0)))

    def test_cached_admission_and_promotion_are_not_new_calls(self):
        for fields in ({"status": "already_admitted"}, {"repeat_suppressed": True},
                       {"admission": {"replayed": True}},
                       {"admission_evidence": "original_letter_ledger"}, {"promotion": {"status": "promoted"}}):
            self.assertTrue(self.native(7, **fields)["native_attempt"]["replayed"])

    def test_channel_clock_evidence_is_strict_and_body_free(self):
        receipt = dict(status="already_admitted", admission_evidence="official_channel_receipt_tool",
                       read_status="explicit_native_tool_receipt", channel_received_at=stamp(1),
                       channel_dispatched_at=stamp(2), channel_receipt_at=stamp(5), channel_event="not-public")
        attempt = self.native(7, scope="original_session", **receipt)["native_attempt"]
        self.assertNotIn("replayed", attempt)
        self.assertNotIn("channel_event", attempt)
        for key in ("channel_received_at", "channel_dispatched_at", "channel_receipt_at"):
            self.assertEqual(attempt[key], receipt[key])
            for bad in ("2026-01-02T00:01:00", "bad", {}, None):
                raw = self.native(7, scope="original_session", **{**receipt, key: bad})
                self.assertNotIn(key, raw["native_attempt"])
                self.assertTrue(raw["native_attempt"]["replayed"])

    def test_lookup_of_uncertain_upload_can_confirm_carrier_without_new_wake(self):
        self.start(0)
        self.finish(1, {"transport": "github", "client": "claude", "status": "submission_unconfirmed"})
        saved = self.finish(70, {"transport": "github", "ok": True, "status": "queue_acknowledged",
                                 "lookup_status": "confirmed", "route_reused": True})
        self.assertEqual(saved.get("status"), "queue_acknowledged")
        self.assertEqual(saved.get("client"), "claude")
        self.assertNotIn("native_attempt", saved)

    def _channel_round_trip(self, retry, delayed=None):
        # Use the offline Channels pump and receipt tool from the sibling fixture.
        # Share a temporary root, releasing its mocks before testing authorization.
        from contextlib import nullcontext
        from hashlib import sha256
        from src.adapters import official_channel as ch, sessions
        from src.adapters.delivery_contract import acceptance
        from src.cli import contact as cli
        from tests import test_r06_codex_channel as fixture

        case = fixture.ChannelAttributionTests()
        clock = fixture.stamp
        with patch.object(fixture.tempfile, "TemporaryDirectory", return_value=nullcontext(self.root)):
            case.setUp()
        try:
            if retry:
                with patch.object(ch, "_available_receiver", return_value=None):
                    refusal = ch._submit_locked(case.root, "letter", fixture.CHAT, client="claude", timeout=1)
                self.assertEqual(refusal["error_code"], "OFFICIAL_CHANNEL_NOT_LOADED")
                case.now, case.read_at = clock(10), clock(12)
            done = 12 if retry else 4 if delayed else 2
            if delayed:
                pending = case.post(tool=None if delayed == "no_ack" else "generic")
                if delayed == "no_ack":
                    self.assertEqual(pending["error_code"], "OFFICIAL_CHANNEL_NO_NATIVE_ACK")
                else:
                    self.assertEqual(pending["read_status"], "unverified")
                case.now = case.read_at = clock(done)
                case.take("receipt", case.sent[0])
                receipt = ch.channel_proof(case.root, "letter", fixture.CHAT)
            else:
                case.read_at = clock(done)
                receipt = case.post(tool="receipt", done=done)
            self.assertEqual(receipt["read_status"], "explicit_native_tool_receipt")
            self.assertEqual(receipt["channel_dispatched_at"], clock(10 if retry else 1))
            digest = sha256(case.sent[0].encode("ascii")).hexdigest()
            self.assertEqual(receipt["channel_event_id"], digest)
        finally:
            case.doCleanups()

        envelope = {**self.original, "id": "letter", "recipient_identity": case.item["recipient_identity"]}

        def submit(native, start, elapsed, inbox):
            with patch.object(contact, "now", return_value=clock(start)):
                issued = contact.before_send(self.root, envelope, None)
            ack = acceptance(native, "queue", sessions.descriptor("claude-channel"))
            result = {"id": "letter", "transport": "local", "client": "claude-channel",
                      "delivery_mode": "queue", "requested_delivery_mode": "queue",
                      "inbox_status": inbox, "inbox_delivery": {"message": {"received_at": clock(0)}},
                      "delivery_receipt": ack, "session_accepted": ack["scope"] == "original_session",
                      "session_status": "accepted_placement_unknown" if ack["scope"] == "original_session"
                                        else native["status"],
                      "session_notification": native}
            result["native_attempt"] = contact.native_attempt(result, clock(elapsed), started_at=issued)
            with patch.object(contact, "now", return_value=clock(elapsed)):
                return contact.after_send(self.root, "letter", result)

        if retry:
            submit(refusal, 0, 1, "received")
        if delayed:
            # At +2 the sender lacks proof. The tool confirms that event at +4.
            # The sender reads the request and receipt files via the real channel_proof.
            initial = submit(pending, 0, 2, "received")
            self.assertEqual(initial["native_attempt"]["channel_event_id"], digest)
            with (patch.object(ch, "channel_proof", wraps=ch.channel_proof) as lookup,
                  patch.object(ch, "_now", return_value=clock(5))):
                self.assertIsNone(contact.dispatch(self.root, "letter", self.reader))
                lookup.assert_not_called()
                submitted = contact.dispatch(self.root, "letter", self.sender)["submission"]
                lookup.assert_called_once_with(self.root, "letter", fixture.CHAT, client="claude")
                self.assertEqual(submitted["resolved_channel_receipt"]["channel_receipt_at"], clock(4))
                self.assertEqual(submitted["native_attempt"], initial["native_attempt"])
                lookup.return_value = {**receipt, "channel_event_id": "f" * 64}
                self.assertEqual(contact.dispatch(self.root, "letter", self.sender)["submission"], initial)
                lookup.return_value = None
                self.assertEqual(contact.dispatch(self.root, "letter", self.sender)["submission"], initial)
        else:
            submitted = submit(receipt, 10 if retry else 0, done, "duplicate" if retry else "received")
        attempt = submitted["native_attempt"]
        self.assertEqual(attempt["stage"], "mailbox" if delayed else "original_session")
        self.assertEqual(attempt["started_at"], clock(0))
        self.assertIs(bool(attempt.get("replayed")), retry)
        if retry:
            self.assertNotIn("channel_event_id", attempt)
        observed = {"ok": True, "id": "letter", "scope": "recipient_mailbox", "read_scope": "session",
                    "received_at": clock(0), "read_at": clock(done)}
        return cli._compute_wake_outcome("read", {**submitted, "id": "letter"},
                                         observation=observed, as_of=clock(done + 1))

    def test_first_official_channel_receipt_keeps_the_actual_wake(self):
        outcome = self._channel_round_trip(False)
        self.assertIs(outcome["woken"], True, outcome)

    def test_refusal_then_timely_official_channel_retry_is_not_a_wake(self):
        outcome = self._channel_round_trip(True)
        self.assertEqual(outcome["woken"], "unconfirmed", outcome)
        self.assertNotIn("announced_at", outcome)

    def test_late_lookup_only_resolves_the_original_authorized_channel_event(self):
        for initial in ("no_ack", "generic"):
            with self.subTest(initial=initial):
                self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
                (self.root / "config.json").write_text(json.dumps({"device": "station"}), encoding="utf-8")
                outcome = self._channel_round_trip(False, initial)
                self.assertIs(outcome["woken"], True, outcome)

    def test_only_first_publication_can_anchor_a_later_channel_lookup(self):
        self.start(0)
        digest = "1" * 64
        pending = dict(scope="unknown", status="unknown", ok=False, error_code="OFFICIAL_CHANNEL_NO_NATIVE_ACK")
        for bad in ("A" * 64, "b" * 63, "c" * 65, "d" * 32, None, 23, {}):
            self.assertNotIn("channel_event_id", self.native(2, **pending, channel_event_id=bad)["native_attempt"])
        first = self.native(2, **pending, channel_event_id=digest, channel_event="private")
        attempt = self.finish(2, first)["native_attempt"]
        self.assertEqual(attempt["channel_event_id"], digest)
        self.assertNotIn("channel_event", attempt)
        for queried in (digest, "2" * 64):
            later = self.native(50, duplicate=True, scope="original_session", status="already_admitted",
                                admission_evidence="official_channel_receipt_tool", repeat_suppressed=True,
                                replayed=True, read_status="explicit_native_tool_receipt", channel_event_id=queried,
                                channel_received_at=stamp(1), channel_dispatched_at=stamp(2), channel_receipt_at=stamp(4))
            self.assertNotIn("channel_event_id", later["native_attempt"])
            self.assertEqual(self.finish(50, later)["native_attempt"], attempt)

    def test_failed_first_attempt_blocks_a_later_channel_digest_even_if_inbox_reports_received(self):
        self.start(0)
        self.finish(1, self.native(1, scope="unknown", status="requires_activation", ok=False,
                                   error_code="OFFICIAL_CHANNEL_NOT_LOADED"))
        self.start(10)
        retry = self.native(12, scope="original_session", status="already_admitted",
                            admission_evidence="official_channel_receipt_tool", channel_event_id="c" * 64,
                            read_status="explicit_native_tool_receipt", channel_received_at=stamp(1),
                            channel_dispatched_at=stamp(10), channel_receipt_at=stamp(12))
        attempt = self.finish(12, retry)["native_attempt"]
        self.assertTrue(attempt["replayed"])
        self.assertNotIn("channel_event_id", attempt)

    def test_hook_replay_keeps_first_pulse_clock(self):
        self.start(0)
        fields = dict(scope="unknown", ok=False, status="requires_activation", error_code="CLAUDE_HOOK_SIGNAL_WRITTEN")
        self.finish(3, self.native(2, **fields))
        attempt = self.finish(301, self.native(300, duplicate=True, **fields))["native_attempt"]
        self.assertTrue(attempt["replayed"])
        self.assertEqual((attempt["started_at"], attempt["observed_at"]), (stamp(0), stamp(2)))

    def envelope(self, key, **kw):
        return {"id": key, "reply_to": "a", "kind": "reply", "text": "answer", "from": "station",
                "to": "station", "sender_endpoint": self.reader, "recipient_identity": self.sender, **kw}

    def deliver(self, seconds, envelope):
        with patch.object(messages, "_timestamp", return_value=stamp(seconds)):
            return messages.handle(self.root, "deliver", envelope)

    def test_receiver_reply_clock_requires_exact_role_endpoints_and_confirmation(self):
        self.deliver(1, self.original)
        for item in (self.envelope("ack", kind="receipt"), self.envelope("message", kind="message"),
                     self.envelope("other", recipient_identity={**self.sender, "session": "other"}),
                     self.envelope("profile", sender_endpoint={**self.reader, "claude_home": "C:/other"})):
            self.start(5, item)
            self.finish(6, {"inbox_status": "received"}, item["id"])
        self.start(7, self.envelope("draft"))
        failed = self.envelope("retry")
        self.start(10, failed)
        self.finish(11, {"inbox_status": "failed"}, "retry")
        self.assertIsNone(contact.first_reply_at(self.root, "a", self.reader))
        self.start(300, failed)
        self.finish(310, {"inbox_status": "received"}, "retry")
        self.finish(500, {"inbox_status": "duplicate"}, "retry")
        self.assertEqual(contact.first_reply_at(self.root, "a", self.reader), stamp(310))
        self.assertIsNone(contact.first_reply_at(self.root, "a", {**self.reader, "claude_home": "C:/other"}))

    def test_legacy_dispatch_does_not_gain_a_role_from_replay(self):
        self.deliver(1, self.original)
        item = self.envelope("old")
        self.start(6, item)
        with closing(contact.database(self.root)) as db, db:
            db.execute("DROP TABLE reply_dispatches")
        self.assertIsNone(contact.first_reply_at(self.root, "a", self.reader))
        self.start(7, item)
        self.finish(8, {"inbox_status": "duplicate"}, "old")
        self.assertIsNone(contact.first_reply_at(self.root, "a", self.reader))

    def test_local_withdrawal_excludes_earlier_success(self):
        self.deliver(1, self.original)
        item = self.envelope("gone")
        self.start(2, item)
        self.deliver(3, item)
        self.finish(4, {"inbox_status": "received"}, "gone")
        self.assertEqual(contact.first_reply_at(self.root, "a", self.reader), stamp(4))
        with messages._database(self.root) as db, db:
            db.execute("UPDATE messages SET withdrawn_at=? WHERE id=?", (stamp(5), "gone"))
        self.assertIsNone(contact.first_reply_at(self.root, "a", self.reader))

    def test_first_active_reply_time_and_latest_visible_reply_are_distinct(self):
        self.deliver(1, self.original)
        for sec, item in ((2, self.envelope("ack", kind="receipt")),
                          (3, self.envelope("other", recipient_identity={**self.sender, "session": "other"})),
                          (20, self.envelope("one")), (360, self.envelope("two"))):
            self.deliver(sec, item)
        def seen():
            linked = contact.related_reply(self.root, "a", self.sender, self.reader)
            return contact.confirmed_delivery(self.root, "a", self.sender, self.reader, {}, linked)[1]
        pair = seen()
        self.assertEqual((pair["id"], pair["received_at"], pair["first_received_at"]),
                         ("two", stamp(360), stamp(20)))
        _, cached = contact.confirmed_delivery(self.root, "a", self.sender, self.reader, {}, None)
        self.assertEqual(cached, pair)
        for key, expected in (("one", stamp(360)), ("two", None)):
            with messages._database(self.root) as db, db:
                db.execute("UPDATE messages SET withdrawn_at=? WHERE id=?", (stamp(400), key))
            self.assertEqual((seen() or {}).get("first_received_at"), expected)

    def test_wait_for_substantive_reply_excludes_untyped_messages_and_receipts(self):
        self.deliver(1, self.original)
        for typ in ("receipt", "message", "reply"):
            self.deliver(5, self.envelope("item-" + typ, kind=typ))
        query = {"reply_to": "a", "timeout": 0, "substantive_only": True}
        self.assertEqual(messages.handle(self.root, "wait", query)["message"]["kind"], "reply")
        self.assertEqual(len(messages._query(self.root, {"reply_to": "a"}, 20)["messages"]), 3)
