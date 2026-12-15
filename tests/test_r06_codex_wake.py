"""Offline sender-side wake evidence, including malformed and mixed-version observations."""
from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import patch

from src.runtime import wake_source as ws


def t(seconds):
    return (datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=seconds)).isoformat()


def mailbox(**kw):
    return dict({"ok": True, "scope": "recipient_mailbox", "id": "letter", "received_at": t(1)}, **kw)


class WakeFacts(unittest.TestCase):
    def setUp(self):
        self.attempt = dict(outcome="accepted", transport="local", stage="current_turn", status="admitted",
                            started_at=t(0), observed_at=t(3), inbox_received_at=t(1))
        self.sent = {"id": "letter", "native_attempt": self.attempt}
        self.notice = dict(announced=True, signal_recorded=True, observed_at=t(60),
                           announcements=[dict(route="file-changed", at=t(5), cause="arrival")])

    def admission(self, state="accepted", obs=None, at=30, reply=None):
        reason = "admitted" if state == "accepted" else "already_read"
        return ws.honest({"woken": True, "reason": reason}, state, self.sent,
                         observation=obs, as_of=t(at), reply=reply)

    def ledger(self, extra=None, **obs):
        notice = {**self.notice, **(extra or {})}
        read = "read_at" in obs
        raw = dict(woken=True, reason="woken_realtime" if read else "woken_realtime_unread",
                   announced_at=t(5), wake_route="file-changed", wake_source="receiver_announcement_ledger")
        return ws.honest(raw, "read" if read else "pending_wake", self.sent,
                         observation=mailbox(wake_source=notice, **obs), as_of=t(12))["woken"]

    def test_delegates_only_confirmed_typed_replies(self):
        who = {"client": "claude", "session": "session"}
        with patch("src.runtime.mail_contact.first_reply_at", return_value=t(12)) as first:
            self.assertEqual(ws.reply_time(None, "letter", who), t(12))
            first.assert_called_once_with(None, "letter", who)

    def test_remote_merge_keeps_one_row_and_propagates_read(self):
        base = {"evidence": mailbox()}
        extra = mailbox(read_at=t(4), read_scope="session", wake_source=self.notice)
        view = ws.merge(base, {"evidence": extra}, "letter")
        self.assertEqual(view["evidence"], extra)
        self.assertNotIn("read_at", base["evidence"])
        for bad in (dict(extra, id="other"), {"id": "other", "evidence": extra},
                    dict(extra, received_at=t(2)), dict(extra, id=None)):
            self.assertIs(ws.merge(base, bad), base)
        self.assertIs(ws.merge(base, extra, "other"), base)
        self.assertEqual(ws.merge(base, dict(extra, withdrawn_at=t(33)))["evidence"]["withdrawn_at"], t(33))

    def test_report_needs_consistent_times_and_a_real_arrival(self):
        self.assertIs(self.ledger(), True)
        for case in ({"announced": False}, {"signal_recorded": False}, {"observed_at": t(4)},
                     {"observed_at": None}, {"observed_at": t(126)}, {"first_route": "wait-hook"},
                     {"announcements": [dict(route="file-changed", at=t(5), cause="swept_up")]}):
            self.assertEqual(self.ledger(case), "unconfirmed", case)
        for fields in (dict(id="other"), dict(id=None), dict(received_at=None), dict(received_at=t(8)),
                       dict(withdrawn_at=t(20)), dict(read_at=t(20), read_scope="device"),
                       dict(read_at=t(2), read_scope="session"), dict(read_at=t(61), read_scope="session")):
            self.assertEqual(self.ledger(**fields), "unconfirmed", fields)
        self.assertIs(self.ledger(read_at=t(6), read_scope="session"), True)

    def test_native_never_restarts_window(self):
        self.assertIs(self.admission(at=120)["woken"], True)
        self.assertEqual(self.admission(at=121)["reason"], "admitted_not_taken_up")
        for field, value in (("started_at", None), ("started_at", t(4)), ("observed_at", t(122)),
                             ("observed_at", "2026-01-01T00:00:02"), ("observed_at", "bad"),
                             ("replayed", True), ("status", "already_admitted"), ("promotion", True),
                             ("placement", "unverified"), ("delivery_mode", "queue"), ("stage", "next_turn")):
            with patch.dict(self.attempt, {field: value}):
                self.assertEqual(self.admission()["woken"], "unconfirmed", field)
        self.assertEqual(self.admission(at=2)["woken"], "unconfirmed")

    def test_read_requires_time_and_scope(self):
        obs = mailbox(read_scope="session", read_at=t(20))
        self.assertIs(self.admission("read", obs, at=200)["woken"], True)
        for bad in (None, dict(obs, read_scope="device"), dict(obs, read_at=t(2)), dict(obs, id="other"),
                    dict(obs, read_at=t(50)), dict(obs, read_at=None), dict(obs, read_at=t(-10))):
            self.assertEqual(self.admission("read", bad)["woken"], "unconfirmed")
        self.assertEqual(self.admission("read", dict(obs, read_at=t(123)), 125)["reason"], "admitted_read_late")

    def test_uses_earliest_reply_never_last_refresh(self):
        early = dict(received_at=t(300), first_received_at=t(15))
        self.assertIs(self.admission("replied", at=320, reply=early)["woken"], True)
        for r in (dict(received_at=t(1)), dict(received_at=t(122)), dict(early, kind="receipt"),
                  dict(early, withdrawn_at=t(5)), dict(early, reply_to="other")):
            self.assertEqual(self.admission("replied", at=320, reply=r)["woken"], "unconfirmed")

    def test_remote_clock_offset(self):
        self.attempt.update(transport="ssh", inbox_received_at=t(-500))
        remote = mailbox(received_at=t(-500), read_at=t(-495), read_scope="session")
        self.assertIs(self.admission("read", remote, 300)["woken"], True)
        self.assertEqual(self.admission("read", dict(remote, read_at=t(-501)))["woken"], "unconfirmed")

    def test_channel_requires_actual_event_receipt(self):
        self.attempt.update(client="claude-channel", stage="original_session", status="already_admitted",
                            read_status="explicit_native_tool_receipt", channel_received_at=t(1),
                            channel_dispatched_at=t(2), channel_receipt_at=t(3))
        self.assertIs(self.admission("read", at=300)["woken"], True)
        for change in ({"channel_dispatched_at": None}, {"channel_receipt_at": t(1)}, {"replayed": True},
                       {"channel_received_at": t(-200)}, {"channel_receipt_at": t(400)}):
            with patch.dict(self.attempt, change):
                self.assertEqual(self.admission("read", at=500)["woken"], "unconfirmed")

    def test_late_lookup_only_proves_original_local_dispatch(self):
        target = dict(client="claude", session="this-session")
        self.attempt.update(client="claude-channel", stage="mailbox", status="unknown",
                            error_code="OFFICIAL_CHANNEL_NO_NATIVE_ACK", outcome="unconfirmed",
                            delivery_mode="queue", channel_event_id="a"*64)
        self.sent.update(inbox_status="received", requested_delivery_mode="queue", session_accepted=False)
        proof = dict(target, message_id="letter", channel_event_id="a"*64, channel_received_at=t(1),
                     channel_dispatched_at=t(2), channel_receipt_at=t(6),
                     read_status="explicit_native_tool_receipt", repeat_suppressed=True, replayed=True)
        original = self.sent
        with patch("src.adapters.official_channel.channel_proof", create=True, return_value=proof) as lookup:
            def resolve():
                return ws.with_channel_proof(None, "letter", target, original)
            self.sent = resolve()
            self.assertNotIn("resolved_channel_receipt", original)
            self.assertEqual(self.sent["native_attempt"]["observed_at"], t(3))
            result = self.admission("read", at=320)
            self.assertIs(result["woken"], True)
            self.assertEqual(result["announced_at"], t(2))
            self.assertEqual(self.admission("read", at=4)["woken"], "unconfirmed")
            self.assertEqual(self.admission("read", obs=mailbox(withdrawn_at=t(3)))["woken"], "unconfirmed")
            for bad in (dict(session="x"), dict(client="workbuddy"), dict(message_id="other"),
                        dict(channel_event_id="c"*64), dict(channel_received_at=t(2)),
                        dict(channel_receipt_at=t(123)), dict(read_status="unverified")):
                lookup.return_value = dict(proof, **bad)
                self.sent = resolve()
                self.assertEqual(self.admission("read", at=320)["woken"], "unconfirmed", bad)
            lookup.reset_mock()
            for invalid in (dict(transport="ssh"), dict(replayed=True), dict(promotion=True),
                            dict(channel_event_id=""), dict(error_code="OFFICIAL_CHANNEL_NOT_LOADED")):
                with patch.dict(self.attempt, invalid):
                    self.assertIs(resolve(), original)
            lookup.assert_not_called()

    def test_queue_request_preserves_original_admission_without_proving_placement(self):
        self.sent.update(requested_delivery_mode="queue", delivery_receipt={"scope": "original_session"})
        self.attempt.update(stage="original_session", delivery_mode="queue", placement="unverified")
        for when in (30, 600):
            result = self.admission(at=when)
            self.assertEqual((result["woken"], result["reason"], result["admitted_at"], result["placement"]),
                             ("unconfirmed", "admitted_placement_unverified", t(3), "unverified"))
        read = self.admission("read", mailbox(read_scope="session", read_at=t(4)))
        self.assertEqual((read["woken"], read["reason"]), ("unconfirmed", "read_wake_source_unverified"))
        with patch.dict(self.attempt, outcome="unconfirmed"):
            self.assertEqual(self.admission()["reason"], "admission_time_unreported")

    def test_only_reported_queue_results_prove_next_turn(self):
        self.sent.update(requested_delivery_mode="queue")
        self.attempt.update(delivery_mode="queue")
        self.assertEqual(self.admission()["reason"], "admitted_placement_unverified")
        for data in ({"session_status": "queued"}, {"status": "already_queued"},
                     {"delivery_receipt": {"scope": "next_turn"}}):
            with patch.dict(self.sent, data):
                self.assertEqual(self.admission()["reason"], "queued_next_turn")
        with patch.dict(self.attempt, status="queued"):
            self.assertEqual(self.admission()["reason"], "queued_next_turn")
        self.assertEqual(self.admission(obs=mailbox(host_placement="next_turn"))["reason"], "queued_next_turn")

    def test_queue_channel_protocol_is_not_a_next_turn_placement(self):
        self.attempt.update(client="claude-channel", stage="original_session", status="already_admitted",
                            read_status="explicit_native_tool_receipt", channel_received_at=t(1),
                            channel_dispatched_at=t(2), channel_receipt_at=t(3), delivery_mode="queue")
        self.sent.update(requested_delivery_mode="queue", session_status="accepted_placement_unknown")
        self.assertIs(self.admission("read")["woken"], True)
        with patch.dict(self.sent, session_status="queued"):
            self.assertEqual(self.admission("read")["woken"], "unconfirmed")
        self.assertEqual(self.admission("read", obs=mailbox(host_placement="next_turn"))["woken"], "unconfirmed")

    def test_malformed_attempt_never_passes(self):
        self.sent["native_attempt"] = "bad"
        self.assertEqual(self.admission()["woken"], "unconfirmed")
        self.assertEqual(ws.honest({"woken": True, "reason": "unknown"}, "ok", {})["woken"], "unconfirmed")
