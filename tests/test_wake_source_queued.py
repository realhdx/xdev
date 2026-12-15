"""1.1.6 (QW1): a letter only queued for the recipient's next turn, and read later, is not a realtime wake.

product/CLIENTS.md: woken=true only when the receiver reported a realtime reminder with its source and time. A native
next-turn (queue) admission records where the host placed the letter, not that the chat was woken then, so reading
it later gives woken="unconfirmed" (read_wake_source_unverified; still unread: queued_next_turn). A receiver
announcement with a realtime route and time still makes it true; a startup reminder stays false; an immediate
(current-turn) admission keeps woken=true with the receiver's admission time while it is taken up within the 120 s
take-up window (R06, refute4 X2: read only 3 minutes after it, as these fixtures' READ_AT is, it is unconfirmed).

The verdicts go through the sender's real status path (src/cli/contact.py _guide_letter -> _compute_wake_outcome ->
claude_hook_state.refine_outcome -> wake_source.honest) with submissions normalized by the real send-time code
(delivery_contract.acceptance, mail_contact.native_attempt). Synthetic IDs and times only; no mailbox, client or
network.
"""
from types import SimpleNamespace
import unittest

from src.adapters import delivery_contract
from src.cli import contact as cli_contact
from src.runtime import mail_contact, wake_source

STARTED_AT = "2026-12-10T00:59:59+00:00"  # the sender issued this ID before publishing it (R06: start bound)
RECEIVED_AT = "2026-12-10T00:59:59.500+00:00"  # the letter reached the recipient mailbox (receiver's clock)
QUEUED_AT = "2026-12-10T01:00:00+00:00"  # the receiver's adapter observed the admission (send time)
# R06: a realtime reminder is caused by the arrival only inside ARRIVAL_WINDOW_SECONDS of it, and taken up only
# within TAKE_UP_SECONDS of the reminder (both 120 s): announced 90.5 s after the arrival, read 90 s after that
# (and 180.5 s after the arrival, past the take-up window of an admission).
ANNOUNCED_AT = "2026-12-10T01:01:30+00:00"  # the receiver's hook announced the letter to the chat
READ_AT = "2026-12-10T01:03:00+00:00"


def codex_submission(mode, native):
    """A Codex send record as the send path stores it: acceptance receipt plus the body-free native attempt."""
    receipt = delivery_contract.acceptance(native, mode)
    result = {"client": "codex", "requested_delivery_mode": mode, "delivery_mode": mode, "transport": "local",
              "session_notification": native, "delivery_receipt": receipt}
    attempt = mail_contact.native_attempt(result, observed_at=QUEUED_AT, started_at=STARTED_AT)
    return {"id": "qw1-letter", "client": "codex", "session_status": native["status"], "session_accepted": True,
            "delivery_receipt": {"scope": receipt["scope"]}, "native_attempt": attempt}


QUEUED = codex_submission("queue", {"ok": True, "status": "queued"})
ALREADY_QUEUED = codex_submission("queue", {"ok": True, "status": "already_queued"})
IMMEDIATE = codex_submission("send_now", {"ok": True, "status": "admitted", "delivery_mode": "send_now",
                                          "admission_evidence": "native_send_now_accepted"})
HOOK = {"id": "qw1-letter", "client": "claude", "native_attempt": {"error_code": "CLAUDE_HOOK_SIGNAL_WRITTEN"}}


def announced(route, *, at=ANNOUNCED_AT, cause="arrival"):
    """A receiver's wake report. R06: an R06 receiver reports each announcement with its cause (v2); the cause is
    what makes a file-changed or wait-hook reminder realtime, so these fixtures name it. cause=None gives the older
    v1 shape (first route and time only), which an R06 sender no longer reads as a realtime wake (see
    tests/test_r06_status_honesty.py)."""
    source = {"announced": True, "first_route": route, "routes": [route]}
    if at:
        source["first_announced_at"] = at
        if cause:
            source["announcements"] = [{"route": route, "at": at,
                                        "cause": "startup" if route == "startup-backlog" else cause}]
            source["observed_at"] = READ_AT
    return source


def verdict(state, submission, source=None, *, read_at=READ_AT, queried_at=READ_AT):
    """recipient_wake_outcome of `msg status` for one letter in `state` (read states carry the read time). R06
    (refute4 X2): read_at and queried_at can be moved to check the take-up window of an admission."""
    record = {"read_at": read_at} if state in ("read", "replied") else {}
    # R06: as msg status observes it (src/cli/contact.py, mail_lifecycle.py): the exact ID, the arrival time and
    # the read scope (only the addressed chat's own read is a take-up).
    observation = {"ok": True, "id": "qw1-letter", "scope": "recipient_mailbox", "received_at": RECEIVED_AT,
                   **record, **({"read_scope": "session"} if record else {})}
    if source is not None:
        observation["wake_source"] = wake_source.check(source)
    target = {"device": "station", "client": submission.get("client", "codex"), "session": "synthetic-chat"}
    result = {"id": "qw1-letter", "delivery": {"state": state, "record": record},
              "recipient_observation": observation, "queried_at": queried_at,
              "dispatch": {"submission": submission, "recipient": target, "intent": "inform"}}
    cli_contact._guide_letter(result, SimpleNamespace(action="status", transport="local"))
    return result["recipient_wake_outcome"]


class FixturesTests(unittest.TestCase):
    def test_the_fixtures_are_what_the_send_path_records(self):
        self.assertEqual((QUEUED["native_attempt"]["outcome"], QUEUED["native_attempt"]["stage"],
                          QUEUED["native_attempt"]["observed_at"]), ("accepted", "next_turn", QUEUED_AT))
        self.assertEqual(QUEUED["delivery_receipt"], {"scope": "next_turn"})
        self.assertEqual(ALREADY_QUEUED["native_attempt"]["stage"], "next_turn")
        self.assertEqual((IMMEDIATE["native_attempt"]["outcome"], IMMEDIATE["native_attempt"]["stage"]),
                         ("accepted", "current_turn"))


class ProbeCasesTests(unittest.TestCase):
    """The 13 sender verdicts of the QW1 probe (Codex public116/probe_wake.py), each checked here."""

    CASES = (
        ("queue", "queued", QUEUED, None, "unconfirmed"),
        ("queue_then_read", "read", QUEUED, None, "unconfirmed"),
        ("queue_then_reply", "replied", QUEUED, None, "unconfirmed"),
        ("queue_then_confirmed_announcement", "read", QUEUED, announced("file-changed"), True),
        ("queue_then_startup", "read", QUEUED, announced("startup-backlog"), False),
        ("already_queued_then_read", "read", ALREADY_QUEUED, None, "unconfirmed"),
        ("queue_proven_by_scope", "read", {"delivery_receipt": {"scope": "next_turn"},
                                           "native_attempt": {"outcome": "accepted", "observed_at": QUEUED_AT}},
         None, "unconfirmed"),
        # R06 (refute4 X2): read 3 minutes (READ_AT) after the current-turn admission, past the 120 s take-up window:
        # unconfirmed (admitted_read_late); it was True before. A read within the window stays True (see
        # RealtimePathsUnchangedTests).
        ("immediate_then_read", "read", IMMEDIATE, None, "unconfirmed"),
        ("read_source_missing", "read", {}, None, "unconfirmed"),
        ("no_hook_notice", "read", HOOK, {"announced": False}, False),
        ("startup-backlog", "read", HOOK, announced("startup-backlog"), False),
        ("file-changed", "read", HOOK, announced("file-changed"), True),
        ("realtime_no_time", "read", HOOK, announced("file-changed", at=None), "unconfirmed"),
    )

    def test_thirteen_verdicts(self):
        self.assertEqual(len(self.CASES), 13)
        for label, state, submission, source, expected in self.CASES:
            with self.subTest(label):
                self.assertEqual(verdict(state, submission, source)["woken"], expected)


class QueuedAdmissionTests(unittest.TestCase):
    def test_queued_then_read_without_an_announcement_is_unconfirmed_with_its_reason(self):
        for state in ("read", "replied"):
            for submission in (QUEUED, ALREADY_QUEUED):
                out = verdict(state, submission)
                self.assertEqual((out["woken"], out["retry"], out["reason"]),
                                 ("unconfirmed", "none", "read_wake_source_unverified"), state)
                self.assertNotIn("wake_source", out)  # the queue time is not offered as a wake time
                self.assertNotIn("announced_at", out)

    def test_a_queued_admission_recorded_as_accepted_is_not_called_a_wake(self):
        # e.g. an older record whose delivery state says accepted while its receipt says next_turn
        out = verdict("accepted", QUEUED)
        self.assertEqual((out["woken"], out["reason"]), ("unconfirmed", "queued_next_turn"))
        direct = wake_source.honest({"woken": True, "retry": "none", "reason": "admitted"}, "accepted",
                                    {"session_status": "queued"})
        self.assertEqual((direct["woken"], direct["reason"]), ("unconfirmed", "queued_next_turn"))

    def test_queued_with_a_later_realtime_announcement_is_true_at_the_announcement_time(self):
        out = verdict("read", QUEUED, announced("file-changed"))
        self.assertEqual((out["woken"], out["reason"], out["wake_source"], out["announced_at"]),
                         (True, "woken_realtime", "receiver_announcement_ledger", ANNOUNCED_AT))
        self.assertNotEqual(out["announced_at"], QUEUED_AT)

    def test_queued_then_a_startup_reminder_stays_false(self):
        out = verdict("read", QUEUED, announced("startup-backlog"))
        self.assertEqual((out["woken"], out["reason"]), (False, "reminded_on_next_start"))


class RealtimePathsUnchangedTests(unittest.TestCase):
    def test_a_claude_file_hook_announcement_with_its_time_stays_true(self):
        native = {"ok": False, "status": "unknown", "outcome": "unknown", "hook_status": "signal_written",
                  "error_code": "CLAUDE_HOOK_SIGNAL_WRITTEN", "listener_state": "watch_expected"}
        receipt = delivery_contract.acceptance(native, "queue")
        result = {"client": "claude", "requested_delivery_mode": "queue", "delivery_mode": "queue",
                  "transport": "local", "session_notification": native, "delivery_receipt": receipt}
        submission = {"id": "qw1-letter", "client": "claude", "session_status": "unknown",
                      "delivery_receipt": {"scope": receipt["scope"]},
                      "native_attempt": mail_contact.native_attempt(result, observed_at=QUEUED_AT)}
        for state in ("read", "replied"):
            out = verdict(state, submission, announced("file-changed"))
            self.assertEqual((out["woken"], out["reason"], out["wake_route"], out["wake_source"], out["announced_at"]),
                             (True, "woken_realtime", "file-changed", "receiver_announcement_ledger", ANNOUNCED_AT))

    def test_a_codex_immediate_admission_stays_true_with_the_admission_time(self):
        # R06 (refute4 X2): true while taken up within the 120 s take-up window (read 60 s after the admission;
        # unread 30 s after it); this test read it 4 minutes later before, which is now unconfirmed.
        prompt, soon = "2026-12-10T01:01:00+00:00", "2026-12-10T01:00:30+00:00"
        read = verdict("read", IMMEDIATE, read_at=prompt, queried_at=prompt)
        self.assertEqual((read["woken"], read["reason"], read["wake_source"], read["announced_at"]),
                         (True, "admitted_then_read", "receiver_admission", QUEUED_AT))
        unread = verdict("accepted", IMMEDIATE, queried_at=soon)
        self.assertEqual((unread["woken"], unread["reason"], unread["wake_source"], unread["announced_at"]),
                         (True, "admitted", "receiver_admission", QUEUED_AT))
        late = verdict("read", IMMEDIATE)
        self.assertEqual((late["woken"], late["reason"], late["admitted_at"], late["read_at"]),
                         ("unconfirmed", "admitted_read_late", QUEUED_AT, READ_AT))
        waiting = verdict("accepted", IMMEDIATE)
        self.assertEqual((waiting["woken"], waiting["reason"], waiting["admitted_at"], waiting["checked_at"]),
                         ("unconfirmed", "admitted_not_taken_up", QUEUED_AT, READ_AT))


if __name__ == "__main__":
    unittest.main()
