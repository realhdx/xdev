"""Cross-route outcomes for an individual letter and distinct copies in a discussion."""

from contextlib import closing, redirect_stdout
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from src.adapters import caller_context, inprocess_cli
from src.cli import contact
from src.runtime import mail_contact, wake_recovery
from src.runtime.delivery_status import summarize


LETTER = "test-letter"
NATIVE_MISS = {
    "id": LETTER, "ok": False, "status": "session_requires_receiver_binding",
    "error_code": "SESSION_RECEIVER_NOT_REGISTERED", "transport": "direct",
    "inbox_status": "received", "session_status": "requires_receiver_binding",
    "session_accepted": False,
}


class DeliveryStatusTests(unittest.TestCase):
    def test_native_failure_then_addressed_read_then_correlated_reply(self):
        pending = summarize(NATIVE_MISS)
        self.assertEqual(pending["state"], "pending_wake")
        self.assertNotEqual(pending["retry"], "retry_same_id")
        self.assertTrue(pending["evidence"])

        observed = {"ok": True, "id": LETTER, "scope": "recipient_mailbox", "status": "observed",
                    "received_at": "2026-01-01T00:00:00Z", "read_at": "2026-01-01T00:00:05Z",
                    "read_scope": "session"}
        self.assertEqual(summarize(NATIVE_MISS, observation=observed)["state"], "read")
        self.assertNotEqual(summarize(NATIVE_MISS, observation={**observed, "read_scope": "device"})["state"], "read")
        response = {"id": "answer", "reply_to": LETTER, "received_at": "2026-01-01T00:00:07Z",
                    "source": "local_addressed_inbox"}
        answered = summarize(NATIVE_MISS, observation=observed, linked_reply=response)
        self.assertEqual((answered["state"], answered["retry"]), ("replied", "never"))
        unavailable = {"ok": False, "id": LETTER, "status": "unconfirmed"}
        self.assertEqual(summarize(NATIVE_MISS, observation=unavailable, linked_reply=response)["state"], "replied")

    def test_relay_acknowledgement_and_host_admission_are_separate(self):
        submitted = {"id": LETTER, "ok": True, "status": "queue_acknowledged", "transport": "github"}
        self.assertEqual(summarize(submitted)["state"], "submitted")
        report = {"schema": "xdev.delivery-report.v1", "message_id": LETTER, "inbox_status": "received",
                  "session_status": "queued", "placement": "next_turn"}
        queued = summarize(submitted, report=report)
        self.assertEqual(queued["state"], "queued")
        accepted = summarize(submitted, report={**report, "session_status": "admitted", "placement": "current_turn"})
        self.assertEqual(accepted["state"], "accepted")
        self.assertNotEqual(accepted["retry"], "retry_same_id")

    def test_a_queued_notice_is_not_reported_as_a_completed_wake(self):
        # E: the host keeps the notice for a later turn, and that turn has not been observed.
        def outcome(state, session_status):
            result = {"id": LETTER, "ok": True, "status": "delivered", "inbox_status": "received",
                      "session_status": session_status, "recipient_identity": TARGET,
                      "delivery": {"state": state, "retry": "check_same_id", "evidence": []}}
            contact.guide(result, SimpleNamespace())
            return result["recipient_wake_outcome"]

        self.assertEqual(outcome("queued", "queued"),
                         {"woken": "unconfirmed", "retry": "none", "reason": "queued_next_turn"})
        # R06 (F5): "admitted" without the receiver's accepted attempt and its observed time is not a wake
        # (this result carries no native_attempt); it was woken=true before R06.
        self.assertEqual(outcome("accepted", "admitted"),
                         {"woken": "unconfirmed", "retry": "none", "reason": "admission_time_unreported"})

    def test_only_definitively_unsent_letter_is_safe_to_submit_again(self):
        uncertain = {"id": LETTER, "ok": False, "status": "submission_unconfirmed",
                     "inbox_status": "unknown", "session_accepted": None}
        verdict = summarize(uncertain)
        self.assertEqual((verdict["state"], verdict["retry"]), ("unknown", "check_same_id"))
        unsent = {"id": LETTER, "ok": False, "status": "no_route_available", "inbox_status": "not_attempted",
                  "route_attempts": [{"transport": "direct", "status": "not_submitted"}]}
        verdict = summarize(unsent)
        self.assertEqual((verdict["state"], verdict["retry"]), ("failed", "retry_same_id"))

    def test_a_withdrawn_letter_stays_withdrawn_despite_confirmed_arrival(self):
        observed = {"id": LETTER, "ok": True, "scope": "recipient_mailbox", "status": "observed",
                    "received_at": "2026-01-01T00:00:00Z", "withdrawn_at": "2026-01-01T00:01:00Z"}
        verdict = summarize(NATIVE_MISS, observation=observed)
        self.assertEqual((verdict["state"], verdict["retry"]), ("withdrawn", "never"))

    def test_parallel_letters_do_not_share_the_other_letters_read_reply_or_host_report(self):
        other = "another-letter"
        unrelated = {"ok": True, "scope": "recipient_mailbox", "id": other, "status": "observed",
                     "read_scope": "session", "read_at": "2026-01-01T00:00:05Z"}
        unrelated_reply = {"id": "other-answer", "reply_to": other, "source": "local_addressed_inbox"}
        unrelated_report = {"schema": "xdev.delivery-report.v1", "message_id": other, "inbox_status": "received",
                            "placement": "current_turn", "session_status": "admitted"}
        verdict = summarize(NATIVE_MISS, report=unrelated_report, observation=unrelated, linked_reply=unrelated_reply)
        self.assertEqual(verdict, summarize(NATIVE_MISS))
        current = {"id": LETTER, "delivery": {"state": "read"}, "communication_intent": "inform",
                   "recipient_observation": {**unrelated, "reply_intent": "will_reply"}}
        contact.guide(current, SimpleNamespace())
        self.assertNotIn("recipient_report", current["follow_up"])
        self.assertNotIn("status_args", current["follow_up"])

    def test_a_later_offline_probe_preserves_only_this_recipient_and_senders_confirmed_read(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "config.json").write_text(json.dumps({"device": "station"}), encoding="utf-8")
        sender, recipient, unrelated = [
            {"device": "station", "client": "dsh", "session": "session-00000000-0000-4000-8000-00000000000" + digit}
            for digit in "123"
        ]
        observed = {"id": LETTER, "ok": True, "scope": "recipient_mailbox", "read_scope": "session",
                    "read_at": "2026-01-01T00:00:05Z"}
        mail_contact.confirmed_delivery(root, LETTER, sender, recipient, observed, None)
        offline = {"id": LETTER, "ok": False, "status": "unconfirmed"}
        for author, target, expected in [(sender, recipient, "read"), (sender, unrelated, "pending_wake"),
                                         (unrelated, recipient, "pending_wake")]:
            with self.subTest(author=author, target=target):
                cached, reply = mail_contact.confirmed_delivery(root, LETTER, author, target, offline, None)
                self.assertEqual(summarize(NATIVE_MISS, observation=cached, linked_reply=reply)["state"], expected)


RECEIVED = "2026-12-01T08:00:00.000+00:00"
SENT = "2026-12-01T08:00:01.000+00:00"
ATTEMPT = {"transport": "direct", "client": "claude", "delivery_mode": "send_now", "inbox_received_at": RECEIVED,
           "status": "requires_activation", "error_code": "CLAUDE_REQUIRES_ACTIVATION",
           "diagnostic_code": "no_live_registration", "outcome": "refused_before_write", "observed_at": SENT}
TARGET = {"device": "desk", "client": "claude", "session": "11111111-1111-4111-8111-111111111111"}
# R06 (D124 item 5): a Claude chat this letter has not reached (here no live registration) is no longer left with the
# generic next step alone; the status names the workable alternatives (file hook, wait hook, the chat's own inbox
# command, keep checking the same ID). Before R06 these cases expected contact.PENDING_WAKE_NEXT exactly.
from src.adapters import claude_hook_state  # noqa: E402
CLAUDE_PENDING_NEXT = contact.PENDING_WAKE_NEXT + " " + claude_hook_state.claude_alternatives(
    TARGET["session"], LETTER, status_args=["msg", "status", LETTER])[1]


def pending(**fields):
    """A pending_wake send result as the CLI builds it, with the native error already removed."""
    return {"id": LETTER, "ok": True, "status": "pending_wake", "inbox_status": "received", "transport": "direct",
            "client": "claude", "session_status": "requires_activation", "recipient_identity": TARGET,
            "delivery": {"state": "pending_wake", "retry": "check_same_id", "evidence": ["inbox_receipt"]},
            "native_attempt": ATTEMPT, "wake_recovery": {"scheduled": True, "worker": "running"}, **fields}


def later(hours):
    return (datetime.fromisoformat(RECEIVED) + timedelta(hours=hours)).isoformat(timespec="milliseconds")


class PendingWakeFollowUpTests(unittest.TestCase):
    """Rewritten P1: report what was observed and when, never a present-tense retry or a guessed cause."""

    def guide(self, result):
        contact.guide(result, SimpleNamespace())
        return result["follow_up"]

    def test_remote_deadlines_use_a_local_clock_bound(self):
        # The remote clock is two days behind the sender. Its declared 10-minute interval is live.
        stamp = datetime.now(timezone.utc)
        there = stamp - timedelta(days=2)
        def iso(value):
            return value.isoformat()
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "config.json").write_text(json.dumps({"device": "station", "peers": {"desk": {}}}), encoding="utf-8")
        fresh = {"source": "local_host", "observed_at": iso(there), "declaration": {
            "state": "maintenance", "source": "recipient_declaration", "observed_at": iso(there),
            "expires_at": iso(there + timedelta(minutes=10))}}
        cached = mail_contact.cached(root, TARGET, refresh=fresh, earliest_sample=iso(stamp))
        attempt = {**ATTEMPT, "inbox_received_at": iso(there), "observed_at": iso(stamp)}
        for minutes, expect in ((1, True), (11, False)):
            result = self.guide(pending(queried_at=iso(stamp + timedelta(minutes=minutes)), preflight=cached,
                                        native_attempt=attempt))
            self.assertEqual("declaration" in result, expect)
            self.assertEqual(result["wake_retry"]["state"], "not_observed")

    def test_remote_cache_without_a_local_request_time_is_history(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "config.json").write_text(json.dumps({"device": "station", "peers": {"desk": {}}}), encoding="utf-8")
        for offset in (timedelta(days=2), timedelta(seconds=-20)):
            with self.subTest(clock_offset=offset):
                peer = datetime.now(timezone.utc) + offset
                declaration = {"state": "maintenance", "source": "recipient_declaration",
                               "observed_at": peer.isoformat(), "expires_at": (peer + timedelta(minutes=10)).isoformat()}
                mail_contact.cached(root, TARGET, refresh={"source": "local_host", "observed_at": peer.isoformat(),
                                    "host_state": "idle", "declaration": declaration})
                cached = mail_contact.cached(root, TARGET)
                self.assertEqual((cached["host_state"], cached["last_host_state"]), ("unknown", "idle"))
                self.assertEqual(cached["age_basis"], "unknown")
                self.assertIsNone(cached["observation_age_seconds"])
                self.assertTrue(cached["host_observation_stale"])
                self.assertNotIn("declaration", cached)
                self.assertEqual(cached["last_declaration"], declaration)
                self.assertNotIn("check_after_declaration_expires", contact.availability_options(cached))
                self.assertNotIn("declaration", self.guide(pending(preflight=cached)))

    def test_local_cache_without_a_request_time_uses_the_same_devices_clock(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "config.json").write_text('{"device":"station","peers":{}}', encoding="utf-8")
        local = {**TARGET, "device": "station"}
        stamp = datetime.now(timezone.utc)
        declaration = {"state": "busy", "source": "recipient_declaration", "observed_at": stamp.isoformat(),
                       "expires_at": (stamp + timedelta(minutes=10)).isoformat()}
        mail_contact.cached(root, local, refresh={"source": "local_host", "observed_at": stamp.isoformat(),
                            "host_state": "busy", "declaration": declaration})
        cached = mail_contact.cached(root, local)
        self.assertEqual(cached["age_basis"], "source_clock")
        self.assertEqual(cached["host_state"], "busy")
        self.assertFalse(cached["declaration"]["expired"])
        self.assertIn("check_after_declaration_expires", contact.availability_options(cached))

    def test_inbox_route_retry_and_latest_check_are_listed_side_by_side_with_times(self):
        with patch.object(mail_contact, "now", return_value=later(1)):
            guidance = self.guide(pending())
        self.assertEqual(guidance["next"], CLAUDE_PENDING_NEXT)
        self.assertEqual(guidance["reason"], "requires_activation")
        self.assertEqual(guidance["inbox"], {"status": "received", "received_at": RECEIVED, "source": "send_result"})
        self.assertEqual(guidance["native_route"], {key: ATTEMPT[key] for key in (
            "transport", "client", "delivery_mode", "status", "error_code", "diagnostic_code", "outcome", "observed_at")})
        self.assertEqual(guidance["wake_retry"], {"scheduled": True, "as_of": later(1), "reported_at": SENT,
                                                  "worker_at_report": "running", "until": later(24),
                                                  "state": "not_observed"})
        self.assertEqual(guidance["last_check"], {"kind": "native_attempt", "at": SENT, "result": "requires_activation"})
        self.assertNotIn("declaration", guidance)

    def test_a_retry_scheduled_earlier_is_history_once_its_window_has_passed(self):
        status = pending(queried_at=later(25), recipient_observation={"ok": False, "id": LETTER, "status": "unconfirmed"})
        guidance = self.guide(status)
        retry = guidance["wake_retry"]
        self.assertEqual((retry["scheduled"], retry["reported_at"], retry["until"], retry["state"], retry["as_of"]),
                         (True, SENT, later(24), "window_ended", later(25)))
        self.assertEqual(guidance["last_check"], {"kind": "recipient_mailbox", "at": later(25), "result": "unconfirmed",
                                                  "status": "unconfirmed"})
        self.assertEqual(guidance["next"], CLAUDE_PENDING_NEXT)
        text = json.dumps(guidance).lower()
        for wording in ("retrying", "is running", "scheduled an automatic", "will wake"):
            self.assertNotIn(wording, text)

    def test_only_a_row_read_now_describes_the_present_retry(self):
        local = {"transport": "local"}
        cases = [
            ({"state": "pending", "due_at": later(2), "until": later(24)}, 3, {"state": "pending", "due_at": later(2)}),
            ({"state": "pending", "due_at": later(23), "until": later(24)}, 24, {"state": "window_ended"}),
            ({"state": "claimed", "due_at": later(2), "until": later(24)}, 3, {"state": "attempt_claimed"}),
            ({"state": "recipient_reported", "due_at": later(2), "until": later(24)}, 3,
             {"state": "stopped", "stop_code": "recipient_reported"}),
            ({"state": "not_found"}, 3, {"state": "unknown"}),
        ]
        for row, hours, expected in cases:
            with self.subTest(row=row):
                retry = self.guide(pending(native_attempt={**ATTEMPT, **local}, recipient_wake=row,
                                           queried_at=later(hours)))["wake_retry"]
                self.assertEqual({key: retry[key] for key in expected}, expected)
                self.assertEqual(retry["reported_at"], SENT)
        for recovery, expected in (({"scheduled": False, "worker": "no_work"}, "not_scheduled"), (None, "not_reported")):
            with self.subTest(recovery=recovery):
                retry = self.guide(pending(wake_recovery=recovery))["wake_retry"]
                self.assertEqual(retry["state"], expected)
                self.assertNotIn("until", retry)

    def test_read_and_linked_reply_show_the_recorded_evidence(self):
        record = {"received_at": RECEIVED, "read_at": later(2)}
        read = self.guide({"id": LETTER, "communication_intent": "request_reply",
                           "delivery": {"state": "read", "retry": "never", "evidence": [], "record": record}})
        self.assertEqual(read["read"], {"at": later(2), "scope": "session"})
        reply = {"id": "answer", "received_at": later(3), "source": "local_addressed_inbox"}
        answered = self.guide({"id": LETTER, "delivery": {"state": "replied", "retry": "never", "evidence": [],
                                                          "record": {**record, "reply": reply}}})
        self.assertEqual(answered, {"confirmed": contact._CONFIRMED["replied"], "read": read["read"], "reply": reply})
        for guidance in (read, answered):
            self.assertNotIn("wake_retry", guidance)
            self.assertNotIn("native_route", guidance)

    def test_only_an_unexpired_time_limited_declaration_explains_a_delay(self):
        self.enterContext(patch.object(mail_contact, "now", return_value=later(1)))
        declared = {"state": "quota_limited", "source": "recipient_declaration", "reason": "daily limit",
                    "observed_at": later(0), "expires_at": later(6), "expired": False}
        guidance = self.guide(pending(preflight={"declaration": declared}))
        self.assertEqual(guidance["declaration"], {key: declared[key] for key in
                                                   ("state", "reason", "observed_at", "expires_at", "source")})
        self.assertEqual(guidance["next"], CLAUDE_PENDING_NEXT +
                         f" The addressed chat declared itself quota_limited until {later(6)}.")
        self.assertEqual(self.guide(pending(recipient_declaration=declared))["declaration"]["state"], "quota_limited")
        for variant in ({"expired": True}, {"expired": None}, {"state": "available"}, {"state": "unknown"},
                        {"expires_at": None}, {"expires_at": "tomorrow"}):
            with self.subTest(variant=variant):
                guidance = self.guide(pending(preflight={"declaration": {**declared, **variant}}))
                self.assertNotIn("declaration", guidance)
                self.assertEqual(guidance["next"], CLAUDE_PENDING_NEXT)

    def test_a_declaration_explains_nothing_once_its_end_time_has_passed(self):
        # "expired" was computed when the snapshot was taken; the end time is compared with this result's time.
        snapshot = {"state": "quota_limited", "source": "recipient_declaration", "observed_at": later(0),
                    "expires_at": later(6), "expired": False}
        for as_of, shown in ((later(5), True), (later(6), False), (later(26), False)):
            for source in ("preflight", "recipient_declaration"):
                fields = {"preflight": {"declaration": snapshot}} if source == "preflight" else {source: snapshot}
                with self.subTest(as_of=as_of, source=source), patch.object(mail_contact, "now", return_value=as_of):
                    guidance = self.guide(pending(**fields))
                    self.assertEqual("declaration" in guidance, shown)
                    if not shown:
                        self.assertEqual(guidance["next"], CLAUDE_PENDING_NEXT)
        # A replayed group copy: the send-time preflight is history and explains nothing by itself.
        with patch.object(mail_contact, "now", return_value=later(1)):
            replayed = self.guide(pending(preflight={"declaration": snapshot}, previously_accepted=True))
            self.assertNotIn("declaration", replayed)
            self.assertEqual(replayed["next"], CLAUDE_PENDING_NEXT)
            current = {**snapshot, "state": "maintenance", "observed_at": later(1), "expires_at": later(2)}
            replayed = self.guide(pending(preflight={"declaration": snapshot}, previously_accepted=True,
                                          recipient_declaration=current))
            self.assertEqual(replayed["declaration"]["state"], "maintenance")

    def test_silence_without_a_declaration_is_reported_as_unconfirmed_not_explained(self):
        silent = {**ATTEMPT, "status": "unknown", "outcome": "unconfirmed"}
        for name in ("error_code", "diagnostic_code"):
            silent.pop(name)
        guidance = self.guide(pending(native_attempt=silent, session_status="unknown", wake_recovery=None,
                                      preflight={"host_state": "unknown"}))
        self.assertEqual(guidance["next"], CLAUDE_PENDING_NEXT)
        self.assertEqual(guidance["native_route"]["outcome"], "unconfirmed")
        self.assertEqual(guidance["last_check"]["result"], "unconfirmed")
        self.assertNotIn("reason", guidance)
        self.assertNotIn("declaration", guidance)
        text = json.dumps(guidance).lower()
        for cause in ("quota", "busy", "maintenance", "offline", "limit"):
            self.assertNotIn(cause, text)

    def test_records_without_native_attempt_or_with_only_a_carrier_report_keep_their_codes(self):
        older = pending(native_attempt=None, error_code="SESSION_RECEIVER_NOT_REGISTERED",
                        session_status="requires_receiver_binding",
                        dispatch={"submission_observed_at": SENT})
        older.pop("native_attempt")
        guidance = self.guide(older)
        self.assertEqual(guidance["native_route"], {"transport": "direct", "client": "claude",
                                                    "status": "requires_receiver_binding", "source": "submission_record",
                                                    "observed_at": SENT, "error_code": "SESSION_RECEIVER_NOT_REGISTERED"})
        self.assertEqual(guidance["wake_retry"]["reported_at"], SENT)
        report = {"schema": "xdev.delivery-report.v1", "message_id": LETTER, "inbox_status": "received",
                  "session_status": "requires_activation", "placement": "unknown"}
        relayed = {"id": LETTER, "transport": "relay", "client": "claude", "report": report, "recipient_identity": TARGET,
                   "delivery": {"state": "pending_wake", "retry": "check_same_id", "evidence": ["carrier_report"]}}
        guidance = self.guide(relayed)
        self.assertEqual(guidance["inbox"], {"status": "received", "received_at": None, "source": "carrier_report"})
        self.assertEqual(guidance["native_route"], {"transport": "relay", "client": "claude", "status": "requires_activation",
                                                    "source": "carrier_report", "observed_at": None})
        self.assertEqual(guidance["wake_retry"]["state"], "not_reported")

    def test_native_attempt_keeps_only_defined_codes_and_times(self):
        message = {"received_at": RECEIVED}
        raw = {"ok": False, "status": "requires_activation", "error_code": "CLAUDE_REQUIRES_ACTIVATION",
               "diagnostic_code": "no_live_registration", "claude_home": "C:/Users/someone/.claude",
               "error_message": "C:/Users/someone/.claude/sessions/1.json", "next_action": "Activate in the GUI"}
        result = {"transport": "local", "client": "claude", "delivery_mode": "send_now", "requested_delivery_mode": "send_now",
                  "session_notification": raw, "delivery_receipt": {"scope": "unknown"},
                  "inbox_delivery": {"message": message}}
        record = mail_contact.native_attempt(result, SENT)
        self.assertEqual(record, {"transport": "local", "client": "claude", "delivery_mode": "send_now",
                                  "inbox_received_at": RECEIVED, "status": "requires_activation",
                                  "error_code": "CLAUDE_REQUIRES_ACTIVATION", "diagnostic_code": "no_live_registration",
                                  "outcome": "refused_before_write", "stage": "mailbox", "observed_at": SENT})
        for unsafe in ({"diagnostic_code": "OSError"}, {"diagnostic_code": "C:/Users/someone"},
                       {"error_code": "bad code: C:/Users/someone"}, {"status": "Path C:/x"}):
            with self.subTest(unsafe=unsafe):
                kept = mail_contact.native_attempt({**result, "session_notification": {**raw, **unsafe}}, SENT)
                self.assertNotIn("someone", json.dumps(kept))
                self.assertNotIn("OSError", json.dumps(kept))
        unknown = mail_contact.native_attempt({**result, "session_notification": {"ok": False, "outcome": "unknown",
                                                                                  "error_code": "TimeoutError"}}, SENT)
        self.assertEqual((unknown["status"], unknown["outcome"]), ("unknown", "unconfirmed"))
        self.assertNotIn("error_code", unknown)
        admitted = mail_contact.native_attempt({**result, "session_notification": {"ok": True, "status": "admitted"},
                                                "delivery_receipt": {"scope": "original_session"}}, SENT)
        self.assertEqual((admitted["outcome"], admitted["stage"]), ("accepted", "original_session"))
        self.assertIsNone(mail_contact.native_attempt({**result, "session_notification": {"status": "not_attempted"}}))
        self.assertIsNone(mail_contact.native_attempt({"transport": "relay", "status": "queue_acknowledged"}))

    def test_a_reused_route_keeps_the_stored_native_attempt(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "config.json").write_text(json.dumps({"device": "station"}), encoding="utf-8")
        envelope = {"id": LETTER, "to": "station", "sender_endpoint": None, "recipient_identity": None}
        mail_contact.before_send(root, envelope, "request_reply")
        mail_contact.after_send(root, LETTER, {"transport": "local", "status": "session_requires_activation",
                                               "inbox_status": "received", "native_attempt": ATTEMPT})
        mail_contact.after_send(root, LETTER, {"transport": "local", "status": "received", "inbox_status": "received",
                                               "route_reused": True})
        with closing(mail_contact.database(root)) as db:
            saved = json.loads(db.execute("SELECT submitted FROM dispatches WHERE id=?", (LETTER,)).fetchone()[0])
        self.assertEqual(saved["native_attempt"], ATTEMPT)

    def test_the_retry_row_lookup_is_read_only(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.assertIsNone(wake_recovery.schedule(root, LETTER, route="local"))
        self.assertFalse((root / "state").exists())

    def test_unreadable_retry_history_preserves_mailbox_receipt(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = root / "state" / "wake-recovery.sqlite3"
        path.parent.mkdir()
        path.write_bytes(b"broken retry database")
        row = wake_recovery.schedule(root, LETTER, route="local")
        self.assertEqual(row, {"state": "unverified"})
        view = self.guide(pending(transport="local", recipient_wake=row, queried_at=later(1)))
        self.assertEqual(view["inbox"]["status"], "received")
        self.assertEqual(view["wake_retry"]["state"], "unknown")


class DiscussionDeliveryTests(unittest.TestCase):
    def test_reusing_group_refreshes_a_read_copy_without_notifying_either_recipient_again(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("src.runtime.wake_worker.ensure", return_value="running"))
        (root / "config.json").write_text(json.dumps({"device": "station"}), encoding="utf-8")
        sender, first, second = ["session-00000000-0000-4000-8000-00000000000" + digit for digit in "123"]
        command = ["msg", "send", "--to", "station", "--client", "dsh", "--session", first,
                   "--also", "station", "dsh", second, "--id", "group-test", "--text", "Please check."]
        with (patch("src.adapters.sessions.discover", return_value={"status": "not_available"}),
              patch("src.adapters.sessions.notify", return_value={
                  "ok": False, "status": "requires_receiver_binding",
                  "error_code": "SESSION_RECEIVER_NOT_REGISTERED"}) as notify):
            with caller_context.bind_dsh(sender):
                submitted = inprocess_cli.invoke(command, root=root)
            self.assertTrue(submitted["ok"], submitted)
            self.assertEqual(submitted["status"], "group_submitted")
            item = next(item for item in submitted["deliveries"] if item["session"] == first)
            self.assertEqual(item["follow_up"]["status_args"], ["msg", "status", item["id"]])
            self.assertEqual(item["native_attempt"]["error_code"], "SESSION_RECEIVER_NOT_REGISTERED")
            self.assertEqual(item["follow_up"]["native_route"]["status"], "requires_receiver_binding")
            self.assertTrue(item["follow_up"]["wake_retry"]["scheduled"])
            self.assertEqual(item["follow_up"]["wake_retry"]["state"], "pending")
            self.assertIn(first, item["follow_up"]["check_receiver_args"])
            with caller_context.bind_dsh(first):
                self.assertTrue(inprocess_cli.invoke(["msg", "read", item["id"]], root=root)["ok"])
            with caller_context.bind_dsh(sender):
                current = inprocess_cli.invoke(command, root=root)
            self.assertEqual(notify.call_count, 2)
        by_recipient = {item["session"]: item for item in current["deliveries"]}
        self.assertEqual(by_recipient[first]["status"], "read")
        self.assertEqual(by_recipient[first]["delivery"]["state"], "read")
        self.assertNotIn("check_receiver_args", by_recipient[first]["follow_up"])
        self.assertEqual(by_recipient[second]["delivery"]["state"], "pending_wake")
        self.assertEqual(by_recipient[second]["follow_up"]["wake_retry"]["state"], "pending")
        self.assertIn(second, by_recipient[second]["follow_up"]["check_receiver_args"])

    def test_reusing_group_explains_a_pending_copy_only_by_the_declaration_in_force_now(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("src.runtime.wake_worker.ensure", return_value="running"))
        (root / "config.json").write_text(json.dumps({"device": "station"}), encoding="utf-8")
        sender, first, second = ["session-00000000-0000-4000-8000-00000000000" + digit for digit in "123"]
        command = ["msg", "send", "--to", "station", "--client", "dsh", "--session", first,
                   "--also", "station", "dsh", second, "--id", "group-decl", "--text", "Please check."]
        recipient = {"device": "station", "client": "dsh", "session": second}
        mail_contact.report_presence(root, recipient, "quota_limited", 600, "daily limit")

        def run(argv):
            with caller_context.bind_dsh(sender):
                return inprocess_cli.invoke(argv, root=root)

        def copy_of(result):
            by_session = {item["session"]: item for item in result["deliveries"]}
            for item in by_session.values():
                self.assertNotIn("recipient_declaration", item)
                self.assertNotIn(contact.REPLAY_DECLARATION, item)
            self.assertNotIn("declaration", by_session[first]["follow_up"])
            for note in ("daily limit", "private free-text note"):
                self.assertNotIn(note, json.dumps(result))
            return by_session[second]

        with (patch("src.adapters.sessions.discover", return_value={"status": "not_available"}),
              patch("src.adapters.sessions.notify", return_value={
                  "ok": False, "status": "requires_receiver_binding",
                  "error_code": "SESSION_RECEIVER_NOT_REGISTERED"})):
            sent = copy_of(run(command))
            self.assertEqual(sent["follow_up"]["declaration"]["state"], "quota_limited")
            # The declaration lapses before its recorded end time; the recipient still has not read.
            with closing(mail_contact.database(root)) as db, db:
                db.execute("UPDATE presence SET expires=?", ("2026-01-01T00:00:00.000+00:00",))
            lapsed = copy_of(run(command))
            status = run(["msg", "status", sent["id"]])
            self.assertTrue(lapsed["previously_accepted"])
            self.assertNotIn("recipient_declaration", lapsed)
            self.assertEqual(lapsed["delivery"]["state"], "pending_wake")
            # The batch journal keeps the send-time snapshot; it is not shown as the present cause.
            self.assertEqual(lapsed["preflight"]["declaration"]["state"], "quota_limited")
            for follow_up in (lapsed["follow_up"], status["follow_up"]):
                self.assertNotIn("declaration", follow_up)
                self.assertEqual(follow_up["next"], contact.PENDING_WAKE_NEXT)
            # A new declaration in force now is what both views explain.
            mail_contact.report_presence(root, recipient, "maintenance", 600, "private free-text note")
            current = copy_of(run(command))
            self.assertEqual(current["preflight"], sent["preflight"])
            self.assertNotIn("reason", current["follow_up"]["declaration"])
            status = run(["msg", "status", sent["id"]])
            self.assertEqual(status["follow_up"]["declaration"]["reason"], "private free-text note")
            for follow_up in (current["follow_up"], status["follow_up"]):
                self.assertEqual(follow_up["declaration"]["state"], "maintenance")
                self.assertIn(follow_up["declaration"]["expires_at"], follow_up["next"])
            mail_contact.report_presence(root, recipient, "available", 600, "")
            available = copy_of(run(command))
            self.assertNotIn("declaration", available["follow_up"])
            self.assertEqual(available["preflight"], sent["preflight"])

    def test_group_displays_the_outcome_of_each_copy_even_when_reusing_the_batch(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "config.json").write_text(json.dumps({"device": "station"}), encoding="utf-8")
        first = "00000000-0000-4000-8000-000000000001"
        second = "00000000-0000-4000-8000-000000000002"
        argv = ["msg", "send", "--to", "station", "--client", "codex", "--session", first,
                "--also", "station", "codex", second, "--id", "group-test", "--text", "test"]

        def send_one(_root, args, **kwargs):
            state = "accepted" if args.session == first else "pending_wake"
            return {"id": args.id, "ok": True, "status": "received", "host": args.to, "client": args.client,
                    "session": args.session, "delivery": {"state": state, "retry": "check_same_id", "evidence": []}}

        with (caller_context.bind_dsh("session-00000000-0000-4000-8000-000000000003"),
              patch("src.cli.main._send", side_effect=send_one) as send):
            original = inprocess_cli.invoke(argv, root=root)
            again = inprocess_cli.invoke(argv, root=root)
        self.assertTrue(original["ok"], original)
        self.assertEqual(original["status"], "group_submitted")
        self.assertEqual(send.call_count, 2)
        items = {item["session"]: item for item in original["deliveries"]}
        self.assertNotEqual(items[first]["id"], items[second]["id"])
        self.assertEqual(items[first]["delivery"]["state"], "accepted")
        self.assertEqual(items[second]["delivery"]["state"], "pending_wake")
        for saved in again["deliveries"]:
            self.assertEqual(saved["delivery"], items[saved["session"]]["delivery"])
            self.assertTrue(saved["previously_accepted"])


class DeliveryThroughCliTests(unittest.TestCase):
    def test_scheduled_worker_uses_the_installation_root_without_a_console(self):
        from src.cli import main
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with (patch.object(main.sys, "stdin", None), patch.object(main.sys, "stdout", None),
              patch.object(main.transport, "home", return_value=root),
              patch("src.runtime.wake_worker._scheduled") as worker):
            self.assertEqual(main.main(["_wake-scheduled"]), 0)
            self.assertEqual(main.main(["_wake-scheduled", "other-root"]), 2)
        worker.assert_called_once_with(root)

    def test_stale_gateway_mailbox_snapshot_does_not_hide_a_newer_addressed_read_on_another_route(self):
        from src.cli import contact
        command = {"op": "status", "id": LETTER, "target": {"device": "station"}}
        received = {"ok": True, "id": LETTER, "scope": "recipient_mailbox", "status": "observed",
                    "received_at": "2026-01-01T00:00:00Z"}
        read = {**received, "read_scope": "session", "read_at": "2026-01-01T00:00:05Z"}
        routes = {"github": {"status": "peer_reported", "evidence": received}, "ssh": read}
        with (patch("src.runtime.mail_routes.candidates", return_value=["github", "ssh"]),
              patch.object(contact, "remote_or_local", side_effect=lambda root, route, cmd: routes[route])):
            observed, attempts = contact.status_checks(None, "github", command, automatic=True)
        self.assertEqual([item["transport"] for item in attempts], ["github", "ssh"])
        self.assertEqual(summarize(NATIVE_MISS, observation=observed.get("evidence") or observed)["state"], "read")

    def test_missing_receiver_then_read_then_original_reply_via_the_public_commands(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        # This test controls the host and reader in-process. The separate worker tests
        # exercise real unattended launches and wait for the child before removing its inbox.
        self.enterContext(patch("src.runtime.wake_worker.ensure", return_value="running"))
        (root / "config.json").write_text(json.dumps({"device": "station"}), encoding="utf-8")
        sender = "session-00000000-0000-4000-8000-000000000001"
        recipient = "session-00000000-0000-4000-8000-000000000002"
        bystander = "session-00000000-0000-4000-8000-000000000003"

        def call(session, *args):
            with caller_context.bind_dsh(session):
                return inprocess_cli.invoke(["msg", *args], root=root)

        with (patch("src.adapters.sessions.discover", return_value={"status": "not_available"}),
              patch("src.adapters.sessions.notify", return_value={
                  "ok": False, "status": "requires_receiver_binding",
                  "error_code": "SESSION_RECEIVER_NOT_REGISTERED"}) as notify):
            delivered = call(sender, "send", "--to", "station", "--client", "dsh", "--session", recipient,
                             "--id", LETTER, "--text", "Please check.", "--wait-reply", "0", "--queue")
            self.assertEqual(delivered["delivery"]["state"], "pending_wake", delivered)
            self.assertTrue(delivered["ok"], delivered)
            self.assertEqual(delivered["follow_up"]["reason"], "requires_receiver_binding")
            # The aggregate result drops the native remediation; its codes stay in native_attempt.
            self.assertNotIn("error_code", delivered)
            self.assertEqual(delivered["next_action"], contact.PENDING_WAKE_NEXT)
            attempt = delivered["native_attempt"]
            self.assertEqual({key: attempt[key] for key in ("transport", "client", "status", "error_code", "outcome")},
                             {"transport": "local", "client": "dsh", "status": "requires_receiver_binding",
                              "error_code": "SESSION_RECEIVER_NOT_REGISTERED", "outcome": "refused_before_write"})
            sent_view = delivered["follow_up"]
            self.assertEqual(sent_view["native_route"]["error_code"], "SESSION_RECEIVER_NOT_REGISTERED")
            self.assertEqual(sent_view["inbox"]["received_at"], attempt["inbox_received_at"])
            self.assertEqual(sent_view["wake_retry"]["state"], "pending")
            self.assertEqual(sent_view["wake_retry"]["reported_at"], attempt["observed_at"])
            self.assertEqual(sent_view["last_check"], {"kind": "native_attempt", "at": attempt["observed_at"],
                                                       "result": "requires_receiver_binding"})
            self.assertEqual(sent_view["next"], contact.PENDING_WAKE_NEXT)
            self.assertEqual(delivered["follow_up"]["status_args"], ["msg", "status", LETTER])
            self.assertEqual(delivered["follow_up"]["check_receiver_args"],
                             ["msg", "preflight", "--to", "station", "--client", "dsh", "--session", recipient])
            waiting = call(sender, "status", LETTER)
            self.assertEqual(waiting["delivery"]["state"], "pending_wake")
            self.assertEqual(waiting["dispatch"]["submission"]["requested_delivery_mode"], "queue")
            self.assertEqual(waiting["follow_up"]["reason"], delivered["follow_up"]["reason"])
            self.assertEqual(waiting["follow_up"]["check_receiver_args"], delivered["follow_up"]["check_receiver_args"])
            self.assertEqual(waiting["dispatch"]["submission"]["native_attempt"], attempt)
            view = waiting["follow_up"]
            self.assertEqual(view["native_route"]["observed_at"], attempt["observed_at"])
            self.assertEqual(view["inbox"], {"status": "received", "received_at": attempt["inbox_received_at"],
                                             "source": "recipient_mailbox"})
            self.assertEqual(view["last_check"], {"kind": "recipient_mailbox", "at": waiting["queried_at"],
                                                  "result": "in_mailbox_unread"})
            self.assertEqual((view["wake_retry"]["state"], view["wake_retry"]["until"]),
                             ("pending", waiting["recipient_wake"]["until"]))
            after_window = (datetime.fromisoformat(waiting["recipient_wake"]["until"]) + timedelta(hours=1)).isoformat()
            with patch.object(mail_contact, "now", return_value=after_window):
                expired = call(sender, "status", LETTER)
            self.assertEqual(expired["delivery"]["state"], "pending_wake")
            self.assertEqual(expired["follow_up"]["wake_retry"]["state"], "window_ended")
            self.assertEqual(expired["follow_up"]["wake_retry"]["reported_at"], attempt["observed_at"])
            self.assertEqual(expired["follow_up"]["next"], contact.PENDING_WAKE_NEXT)
            self.assertFalse(call(bystander, "status", LETTER)["ok"])

            self.assertTrue(call(recipient, "read", LETTER)["ok"])
            read = call(sender, "status", LETTER)
            self.assertEqual(read["delivery"]["state"], "read")
            self.assertEqual(read["follow_up"]["read"], {"at": read["delivery"]["record"]["read_at"], "scope": "session"})
            self.assertNotIn("wake_retry", read["follow_up"])
            self.assertTrue(call(recipient, "report", LETTER, "--work-state", "completed", "--reply-intent", "will_reply")["ok"])
            promised = call(sender, "status", LETTER)["follow_up"]
            self.assertEqual(promised["recipient_report"], {"work_state": "completed", "reply_intent": "will_reply"})
            self.assertEqual(promised["status_args"], ["msg", "status", LETTER])
            self.assertNotIn("check_receiver_args", promised)
            reply = call(recipient, "reply", LETTER, "--id", "test-answer", "--text", "Checked.")
            self.assertTrue(reply["ok"], reply)
            answered = call(sender, "status", LETTER)
            self.assertEqual(answered["delivery"]["state"], "replied")
            self.assertEqual(answered["linked_reply"]["id"], reply["id"])
            self.assertNotIn("status_args", answered["follow_up"])
            self.assertEqual(answered["follow_up"]["reply"]["id"], reply["id"])
            self.assertEqual(answered["follow_up"]["read"], read["follow_up"]["read"])
            self.assertEqual(notify.call_count, 1)

    def test_local_status_explains_a_delay_only_with_the_recipients_unexpired_declaration(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("src.runtime.wake_worker.ensure", return_value="running"))
        (root / "config.json").write_text(json.dumps({"device": "station"}), encoding="utf-8")
        sender = "session-00000000-0000-4000-8000-000000000001"
        recipient = "session-00000000-0000-4000-8000-000000000002"

        def status():
            with caller_context.bind_dsh(sender):
                return inprocess_cli.invoke(["msg", "status", LETTER], root=root)["follow_up"]

        with (patch("src.adapters.sessions.discover", return_value={"status": "not_available"}),
              patch("src.adapters.sessions.notify", return_value={"ok": False, "status": "unknown", "outcome": "unknown"})):
            with caller_context.bind_dsh(sender):
                sent = inprocess_cli.invoke(["msg", "send", "--to", "station", "--client", "dsh", "--session", recipient,
                                             "--id", LETTER, "--text", "Please check.", "--wait-reply", "0"], root=root)
            self.assertEqual(sent["delivery"]["state"], "pending_wake", sent)
            silent = status()
            self.assertEqual(silent["next"], contact.PENDING_WAKE_NEXT)
            self.assertEqual(silent["native_route"]["outcome"], "unconfirmed")
            self.assertNotIn("declaration", silent)
            mail_contact.report_presence(root, {"device": "station", "client": "dsh", "session": recipient},
                                         "quota_limited", 600, "daily limit")
            declared = status()
            self.assertEqual((declared["declaration"]["state"], declared["declaration"]["reason"]),
                             ("quota_limited", "daily limit"))
            self.assertIn(declared["declaration"]["expires_at"], declared["next"])
            with closing(mail_contact.database(root)) as db, db:
                db.execute("UPDATE presence SET expires=?", ("2026-01-01T00:00:00.000+00:00",))
            lapsed = status()
            self.assertNotIn("declaration", lapsed)
            self.assertEqual(lapsed["next"], contact.PENDING_WAKE_NEXT)

    def test_reply_queue_mode_is_explicit_preserves_id_and_scopes_checks(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "config.json").write_text(json.dumps({"device": "station"}), encoding="utf-8")
        author = "11111111-1111-4111-8111-111111111111"
        receiver = "session-22222222-2222-4222-8222-222222222222"
        with (patch("src.adapters.sessions.discover", return_value={"status": "ready"}),
              patch("src.adapters.sessions.notify", return_value={"ok": True, "status": "queued"}) as notify):
            from src.runtime import messages
            # A stored queue-only callback from a previous release can lack a delivery mode.
            letter = messages.handle(root, "deliver", {"id": "legacy-queue-return", "from": "station", "to": "station",
                                      "text": "Review?", "reply_endpoint": {"device": "station", "client": "antigravity", "session": author},
                                      "recipient_endpoint": {"device": "station", "client": "dsh", "session": receiver}})
            args = ["msg", "reply", letter["id"], "--text", "Reviewed.", "--intent", "inform"]
            with caller_context.bind_dsh(receiver):
                immediate = inprocess_cli.invoke(args, root=root)
                self.assertEqual(immediate["inbox_status"], "not_attempted", immediate)
                self.assertEqual(immediate["follow_up"]["reason"], "DELIVERY_MODE_UNSUPPORTED")
                self.assertEqual(immediate["follow_up"]["reuse_id"], immediate["id"])
                self.assertNotIn("status_args", immediate["follow_up"])
                self.assertEqual(immediate["delivery"]["retry"], "retry_same_id")
                self.assertEqual(immediate["follow_up"]["check_receiver_args"],
                                 ["msg", "preflight", "--to", "station", "--client", "antigravity", "--session", author])
                probe = inprocess_cli.invoke(immediate["follow_up"]["check_receiver_args"], root=root)
                self.assertEqual(probe["preflight"]["host_state"], "unknown")
                self.assertEqual(probe["preflight"]["next_options"], ["use_supported_delivery_mode"])
                self.assertEqual(probe["sender_adapter_modes"]["supported"], ["queue"])
                self.assertFalse(inprocess_cli.invoke(["msg", "status", immediate["id"]], root=root)["ok"])
                queued = inprocess_cli.invoke([*args, "--queue"], root=root)
                self.assertEqual(queued["id"], immediate["id"])
                self.assertEqual(queued["requested_delivery_mode"], "queue", queued)
                self.assertEqual(queued["delivery"]["state"], "queued")
                self.assertNotIn("check_receiver_args", queued["follow_up"])
                self.assertEqual(queued["inbox_delivery"]["message"]["reply_to"], letter["id"])
                conflict = inprocess_cli.invoke([*args, "--queue", "--steer"], root=root)
                self.assertFalse(conflict["ok"])
            self.assertEqual(notify.call_count, 1)

    def test_pre_submission_return_identity_and_missing_original_give_distinct_repairs(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "config.json").write_text(json.dumps({"device": "station"}), encoding="utf-8")
        target = "session-00000000-0000-4000-8000-000000000001"
        with caller_context.bind(None):
            missing = inprocess_cli.invoke(["msg", "send", "--to", "station", "--client", "dsh",
                                            "--session", target, "--id", "unsent", "--text", "Review?"], root=root)
        with caller_context.bind_dsh(target):
            reply = inprocess_cli.invoke(["msg", "reply", "unknown-original", "--text", "Reply."], root=root)
        self.assertEqual(missing["follow_up"]["reason"], "RETURN_ENDPOINT_REQUIRED")
        self.assertEqual(reply["follow_up"]["reason"], "REPLY_SOURCE_NOT_FOUND")
        for result in (missing, reply):
            self.assertNotIn("status_args", result["follow_up"])
            self.assertNotIn("check_receiver_args", result["follow_up"])

    def test_channel_preflight_shows_selected_adapter_mode_and_qualifies_physical_chat_probe(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "config.json").write_text(json.dumps({"device": "station"}), encoding="utf-8")
        session = "11111111-1111-4111-8111-111111111111"
        with patch("src.adapters.sessions.discover", return_value={"status": "ready"}):
            result = inprocess_cli.invoke(["msg", "preflight", "--to", "station", "--client", "claude-channel",
                                           "--session", session], root=root)
        self.assertEqual(result["sender_adapter_modes"]["client"], "claude-channel")
        self.assertEqual(result["preflight"]["probed_client"], "claude")
        self.assertEqual(result["preflight"]["selected_adapter_readiness"], "unverified")


class GuidedKeyOrderTests(unittest.TestCase):
    """Plan B: the wake verdict and follow-up come right after ok and id; no key or value changes."""

    LEAD = ["ok", "id", "recipient_wake_outcome", "follow_up"]

    def test_reordering_keeps_every_key_and_value(self):
        from src.cli import main
        single = pending(queried_at=later(1))
        contact.guide(single, SimpleNamespace())
        group = {"ok": True, "status": "group_submitted", "id": "group-letter",
                 "deliveries": [deepcopy(single), {"ok": True, "id": "copy-without-guidance", "status": "received"}]}
        for result in (single, group):
            with self.subTest(result=result["id"]):
                ordered = main._guided_order(deepcopy(result))
                self.assertEqual(ordered, result)
                self.assertEqual(json.loads(json.dumps(ordered)), result)
        self.assertEqual(list(main._guided_order(deepcopy(single)))[:4], self.LEAD)

    def test_cli_and_mcp_send_and_status_lead_with_the_wake_verdict(self):
        from src.cli import main
        from src.runtime import wake_worker
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(wake_worker.wait_async_launches)
        (root / "config.json").write_text(json.dumps({"device": "station"}), encoding="utf-8")
        sender = "session-00000000-0000-4000-8000-000000000001"
        recipient = "session-00000000-0000-4000-8000-000000000002"
        self.enterContext(patch.dict("os.environ", {"XDEV_FORBID_REAL_SCHEDULER": "1", "XDEV_NO_REAL_SCHEDULER": "1"}))
        self.enterContext(patch("src.runtime.wake_worker.ensure", return_value="running"))
        self.enterContext(patch("subprocess.Popen", side_effect=AssertionError("No real providers")))
        self.enterContext(patch.object(main.transport, "home", return_value=root))
        self.enterContext(patch("src.adapters.sessions.discover", return_value={"status": "not_available"}))
        self.enterContext(patch("src.adapters.sessions.notify", return_value={
            "ok": False, "status": "requires_receiver_binding", "error_code": "SESSION_RECEIVER_NOT_REGISTERED"}))

        def mcp(*args):
            with caller_context.bind_dsh(sender):
                return inprocess_cli.invoke(["msg", *args], root=root)

        def cli(*args):
            # The printed JSON line, as a shell caller receives it.
            stream = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
            with caller_context.bind_dsh(sender), redirect_stdout(stream):
                main.main(["msg", *args])
                stream.flush()
                return json.loads(stream.buffer.getvalue().decode("utf-8"))

        for name, call in (("mcp", mcp), ("cli", cli)):
            letter = "order-" + name
            sent = call("send", "--to", "station", "--client", "dsh", "--session", recipient,
                        "--id", letter, "--text", "Please check.")
            status = call("status", letter)
            for label, result in (("send", sent), ("status", status)):
                with self.subTest(caller=name, action=label):
                    self.assertEqual(result["delivery"]["state"], "pending_wake", result)
                    self.assertEqual(list(result)[:4], self.LEAD)
