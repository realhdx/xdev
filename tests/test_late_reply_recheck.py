"""1.1.6 (M01): a late reply whose mailbox check failed once is re-checked by the recovery entry and woken once.

wait_ended() and sweep() end a row and then look in the mailbox for a reply that already arrived. review.11 lost the
wake when that lookup raised (e.g. sqlite3.OperationalError "database is locked"): the row stayed 'ended', sweep()
only took 'waiting' rows and on_arrival() only fires for a new arrival. These tests inject the error at the mailbox
read (messages._database(write=False)) and check: one wake after recovery, a bounded number of checks with an honest
status, no wake for a read or recalled reply, one wake when on_arrival and sweep race, an unknown submission never
submitted again, the msg wait --reply-to re-arm path, and a ledger written by review.11.

Round 2 (M01-C1): where no marker can be written (the reply arrives while late-replies.sqlite3 itself is locked, a
real second SQLite connection here; or review.10/11 left the row plain 'ended'), sweep()'s throttled scan finds the
unread reply and wakes once; a lock that outlasts the rechecks, a reply the wait already returned (resume could not
re-arm the row), the scan's throttle, races and an unknown submission are covered as well.

Scan window (ScanWindowTests): a lost wake behind a full page (SCAN_ROWS newer plain rows, or SCAN_LOOKUPS newer rows
with unmatched unread replies) is reached by the next page and woken once; a row whose lookup always raises is passed
over; a busy mailbox ends the scan and the same row comes first next time; with nothing owed the stamp is left alone;
the stamp holds only two numbers, and an empty, broken or stale stamp starts from the newest page.

Temporary folders, a simulated clock and a fake wake route only (RecoveryEntryCliTests: the P4 fixture with the real
CLI and the xdev hook route on a synthetic profile); no client, network, scheduler or real profile.
"""
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from src.runtime import late_reply, mail_lifecycle, messages

try:  # fixtures only (these bases define no tests)
    from test_claude_p4_routes import P4Base
    from test_claude_wake_routes import CHAT, CHAT_B
except ImportError:  # pragma: no cover - loaded as tests.<name>
    from tests.test_claude_p4_routes import P4Base
    from tests.test_claude_wake_routes import CHAT, CHAT_B

SENDER = {"device": "station", "client": "codex", "session": "10000000-0000-4000-8000-000000000001"}
REPLIER = {"device": "station", "client": "claude", "session": "10000000-0000-4000-8000-000000000002"}
# The late_replies schema and row writer of 1.1.5-review.10/11, frozen (src/runtime/late_reply.py of review.11).
R11_DDL = ("CREATE TABLE IF NOT EXISTS late_replies (request_id TEXT PRIMARY KEY, peer TEXT NOT NULL, "
           "fallback TEXT NOT NULL, expected_sender TEXT, created REAL NOT NULL, wait_until REAL NOT NULL, "
           "state TEXT NOT NULL, reply_id TEXT, outcome TEXT, detail TEXT, at REAL NOT NULL)")
R11_COLUMNS = ["request_id", "peer", "fallback", "expected_sender", "created", "wait_until", "state", "reply_id",
               "outcome", "detail", "at"]
REAL_DATABASE = messages._database


class RecheckBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="m01-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / "config.json").write_text(json.dumps({"device": "station", "peers": {}}), encoding="utf-8")
        self.t0 = time.time()
        self.calls = []
        self.outcome = ("queued_to_codex", {"route": "codex_queue", "status": "queued"})
        self.dispatch_delay = 0.0
        self.lock = threading.Lock()
        patcher = patch.dict(late_reply.DISPATCH, {"codex": self.fake_dispatch})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.failures = 0  # mailbox read errors still to inject
        self.injected = 0
        self.reads = 0  # read-only mailbox opens inside self.mailbox() (sweep() always runs inside it)

    # -- fixtures

    def fake_dispatch(self, root, message, endpoint):
        with self.lock:
            self.calls.append(message["id"])
        if self.dispatch_delay:
            time.sleep(self.dispatch_delay)
        return self.outcome

    def exchange(self, key, *, wait_seconds=30):
        """Original letter, armed wait, and its reply already in the mailbox while the wait still runs."""
        messages.handle(self.root, "deliver", {
            "id": key, "from": "station", "to": "station", "kind": "message", "text": "question",
            "sender_endpoint": SENDER, "recipient_identity": REPLIER,
            "reply_endpoint": {"device": "station", "channel": "tool_result", "request_id": key}})
        self.assertTrue(late_reply.register(self.root, key, SENDER, peer="station", wait_seconds=wait_seconds,
                                            expected_sender=REPLIER))
        answer = self.answer(key)
        self.assertNotIn("late_reply_wake", messages.handle(self.root, "deliver", answer))  # the wait returns it
        return answer

    def answer(self, key, suffix="-answer"):
        return {"id": key + suffix, "from": "station", "to": "station", "kind": "reply", "text": "answer",
                "reply_to": key, "sender_endpoint": REPLIER, "recipient_identity": SENDER}

    def original(self, key):
        messages.handle(self.root, "deliver", {
            "id": key, "from": "station", "to": "station", "kind": "message", "text": "question",
            "sender_endpoint": SENDER, "recipient_identity": REPLIER,
            "reply_endpoint": {"device": "station", "channel": "tool_result", "request_id": key}})

    def ended_before_reply(self, key):
        """Original letter, armed wait that ends with nothing arrived: a plain 'ended' row (the usual case)."""
        self.original(key)
        self.assertTrue(late_reply.register(self.root, key, SENDER, peer="station", wait_seconds=30,
                                            expected_sender=REPLIER))
        with self.at(5):
            ended = late_reply.wait_ended(self.root, key, got_reply=False)
        self.assertEqual(ended["state"], "ended")
        self.assertNotIn("outcome", ended)
        return self.answer(key)

    @contextmanager
    def ledger_lock(self, mode):
        """A real lock on late-replies.sqlite3 held by a second connection (EXCLUSIVE: no reads; IMMEDIATE: reads
        only), as another xdev process would hold it."""
        db = sqlite3.connect(self.root / "state" / late_reply.DB_NAME, timeout=5, isolation_level=None)
        try:
            db.execute(f"BEGIN {mode}")
            yield
        finally:
            if db.in_transaction:
                db.execute("ROLLBACK")
            db.close()

    @contextmanager
    def at(self, seconds):
        with patch.object(time, "time", return_value=self.t0 + seconds):
            yield

    @contextmanager
    def mailbox(self, failures):
        """The next `failures` read-only opens of the mailbox raise sqlite3.OperationalError (-1: every one)."""
        self.failures = failures

        def database(*args, **kwargs):
            self.reads += kwargs.get("write") is False
            if kwargs.get("write") is False and self.failures:
                self.failures -= 1 if self.failures > 0 else 0
                self.injected += 1
                raise sqlite3.OperationalError("database is locked")
            return REAL_DATABASE(*args, **kwargs)

        with patch.object(messages, "_database", database):
            yield
        self.failures = 0

    def sweep(self, seconds, *, failures=0):
        with self.at(seconds), self.mailbox(failures):
            return late_reply.sweep(self.root)

    def raw(self, key):
        with closing(sqlite3.connect(self.root / "state" / late_reply.DB_NAME)) as db:
            db.row_factory = sqlite3.Row
            return dict(db.execute("SELECT * FROM late_replies WHERE request_id=?", (key,)).fetchone())

    def assert_pending(self, view, checks, reason="reply_lookup_failed"):
        self.assertEqual((view["state"], view["outcome"], view.get("reason"), view["next"], view["checks"]),
                         ("ended", late_reply.CHECK_PENDING, reason, "recheck_on_next_msg", checks))


class FailedCheckRecoveryTests(RecheckBase):
    def test_wait_ended_with_one_lookup_error_is_woken_once_by_a_later_sweep(self):
        answer = self.exchange("m01-we")
        with self.at(5), self.mailbox(1):
            ended = late_reply.wait_ended(self.root, "m01-we", got_reply=False)
        self.assertEqual(self.injected, 1)
        self.assertEqual(self.calls, [])
        self.assert_pending(ended, 1)
        self.assertIn("could not yet check", ended["note"])  # never "no reply"
        self.assert_pending(late_reply.status(self.root, "m01-we"), 1)
        self.assert_pending(late_reply.for_letter(self.root, "m01-we"), 1)
        self.sweep(10)  # within RECHECK_SECONDS of the failed check: not yet
        self.assertEqual(self.calls, [])
        self.sweep(60)
        self.assertEqual(self.calls, [answer["id"]])
        for seconds in (120, 900, 3600):
            self.sweep(seconds)
        with self.at(3700):
            self.assertNotIn("late_reply_wake", messages.handle(self.root, "deliver", answer))  # same envelope again
        self.assertEqual(self.calls, [answer["id"]])
        view = late_reply.status(self.root, "m01-we")
        self.assertEqual((view["state"], view["outcome"], view["reply_id"]), ("delivered", "queued_to_codex",
                                                                              answer["id"]))
        self.assertNotIn("checks", view)

    def test_sweep_with_one_lookup_error_is_woken_once_by_the_next_sweep(self):
        answer = self.exchange("m01-sw")
        done = self.sweep(600, failures=1)  # the waiting process exited without wait_ended
        self.assertEqual(self.injected, 1)
        self.assertEqual(self.calls, [])
        self.assertEqual(done[0]["outcome"], late_reply.CHECK_PENDING)
        self.assert_pending(late_reply.status(self.root, "m01-sw"), 1)
        for seconds in (660, 900, 3600):
            self.sweep(seconds)
        self.assertEqual(self.calls, [answer["id"]])
        self.assertEqual(late_reply.status(self.root, "m01-sw")["state"], "delivered")

    @contextmanager
    def counted_checks(self):
        """Count the per-row mailbox checks (_arrived_reply) apart from the scan's single query."""
        self.checked = []
        real = late_reply._arrived_reply

        def counted(root, row):
            self.checked.append(row["request_id"])
            return real(root, row)

        with patch.object(late_reply, "_arrived_reply", counted):
            yield

    def test_a_lookup_that_keeps_failing_stops_after_the_limit_and_says_it_gave_up(self):
        answer = self.exchange("m01-gone")
        with self.counted_checks():
            with self.at(5), self.mailbox(-1):
                late_reply.wait_ended(self.root, "m01-gone", got_reply=False)
            for step in range(1, 10):
                self.sweep(5 + step * 60, failures=-1)
            self.assertEqual(len(self.checked), late_reply.CHECK_LIMIT)  # the first check plus the bounded rechecks
            # The other failed reads are the scan's one query per pass, at most once per SCAN_SECONDS.
            self.assertLessEqual(self.injected - late_reply.CHECK_LIMIT, 9 - (late_reply.CHECK_LIMIT - 1))
            view = late_reply.status(self.root, "m01-gone")
            self.assertEqual((view["state"], view["outcome"], view["reason"], view["next"], view["checks"]),
                             ("ended", late_reply.CHECK_GAVE_UP, "reply_lookup_failed", "check_inbox",
                              late_reply.CHECK_LIMIT))
            self.assertEqual(self.calls, [])
            # A second wait_ended (e.g. resume could not re-arm the row) only reports it: no fifth check.
            with self.at(600), self.mailbox(-1):
                view = late_reply.wait_ended(self.root, "m01-gone", got_reply=False)
            self.assertEqual((view["outcome"], len(self.checked)), (late_reply.CHECK_GAVE_UP, late_reply.CHECK_LIMIT))
            self.assertIn("stopped its quick rechecks", view["note"])
            # Round 2: the mailbox works again; the scan (not a recheck) finds the reply and wakes the chat once ...
            self.sweep(3600)
            self.assertEqual(self.calls, [answer["id"]])
            # ... and nothing wakes it again: more sweeps, the same envelope again, another wait_ended.
            for seconds in (3700, 3800):
                self.sweep(seconds)
            with self.at(3900):
                self.assertNotIn("late_reply_wake", messages.handle(self.root, "deliver", answer))
                self.assertEqual(late_reply.wait_ended(self.root, "m01-gone", got_reply=False)["state"], "delivered")
        self.assertEqual(self.calls, [answer["id"]])

    def test_a_given_up_row_whose_reply_comes_later_is_woken_once_by_the_arrival(self):
        self.original("m01-gone2")
        late_reply.register(self.root, "m01-gone2", SENDER, peer="station", wait_seconds=30, expected_sender=REPLIER)
        with self.at(5), self.mailbox(-1):
            late_reply.wait_ended(self.root, "m01-gone2", got_reply=False)
        for step in range(1, 6):
            self.sweep(5 + step * 60, failures=-1)
        self.assertEqual(late_reply.status(self.root, "m01-gone2")["outcome"], late_reply.CHECK_GAVE_UP)
        answer = self.answer("m01-gone2")
        with self.at(1000):
            wake = messages.handle(self.root, "deliver", answer)["late_reply_wake"]
            self.assertNotIn("late_reply_wake", messages.handle(self.root, "deliver", answer))
        for seconds in (1100, 1200):
            self.sweep(seconds)
        self.assertEqual((wake["state"], self.calls), ("delivered", [answer["id"]]))

    def test_a_check_cut_off_before_recording_its_result_counts_and_is_given_up_at_the_limit(self):
        self.original("m01-cut")
        late_reply.register(self.root, "m01-cut", SENDER, peer="station", wait_seconds=30, expected_sender=REPLIER)
        with closing(late_reply._db(self.root)) as db, db:  # as if the last claimed check died mid-way
            db.execute("UPDATE late_replies SET state='ended', outcome=?, detail=?, at=? WHERE request_id='m01-cut'",
                       (late_reply.CHECK_PENDING, late_reply._marker(late_reply.CHECK_LIMIT), self.t0))
        with self.counted_checks():
            self.sweep(60)
        self.assertEqual(self.checked, [])  # no check beyond the limit
        view = late_reply.status(self.root, "m01-cut")
        self.assertEqual((view["outcome"], view["reason"], view["next"]),
                         (late_reply.CHECK_GAVE_UP, "reply_check_unfinished", "check_inbox"))
        self.assertEqual(self.calls, [])
        # Round 2: a reply whose arrival wake is lost later (as if the ledger were locked) is found by the scan, once.
        answer = self.answer("m01-cut")
        with self.at(100), patch.object(late_reply, "on_arrival", return_value=None):
            messages.handle(self.root, "deliver", answer)
        for seconds in (200, 900):
            self.sweep(seconds)
        self.assertEqual(self.calls, [answer["id"]])

    def test_a_failed_check_ends_the_sweep_pass_and_the_other_rows_are_not_counted(self):
        first = self.exchange("m01-a", wait_seconds=10)
        second = self.exchange("m01-b", wait_seconds=20)
        self.sweep(600, failures=-1)
        self.assertEqual(self.injected, 1)
        self.assertEqual(self.raw("m01-b")["state"], "waiting")  # untouched in this pass
        self.sweep(660)
        self.assertEqual(sorted(self.calls), sorted([first["id"], second["id"]]))


class NoSecondWakeTests(RecheckBase):
    def pending(self, key):
        answer = self.exchange(key)
        with self.at(5), self.mailbox(1):
            late_reply.wait_ended(self.root, key, got_reply=False)
        self.assert_pending(late_reply.status(self.root, key), 1)
        return answer

    def test_a_reply_read_before_the_recheck_is_not_woken(self):
        answer = self.pending("m01-read")
        messages.handle(self.root, "receipt", {"id": answer["id"], "reader_endpoint": SENDER})
        with REAL_DATABASE(self.root, write=False) as db:
            self.assertIsNotNone(db.execute("SELECT read_at FROM messages WHERE id=?", (answer["id"],)).fetchone()[0])
        for seconds in (60, 900, 3600):
            self.sweep(seconds)
        self.assertEqual(self.calls, [])
        view = late_reply.status(self.root, "m01-read")
        self.assertEqual(view["state"], "ended")
        self.assertNotIn("outcome", view)  # the check completed: nothing unread to wake for

    def test_a_reply_recalled_before_the_recheck_is_not_woken(self):
        answer = self.pending("m01-recall")
        self.assertTrue(mail_lifecycle.apply(self.root, {"op": "recall", "id": answer["id"], "actor": REPLIER})["ok"])
        for seconds in (60, 900, 3600):
            self.sweep(seconds)
        self.assertEqual(self.calls, [])
        self.assertNotIn("outcome", late_reply.status(self.root, "m01-recall"))

    def test_an_arrival_and_a_sweep_racing_on_a_pending_row_wake_once(self):
        self.dispatch_delay = 0.05
        for number in range(6):
            key = f"m01-race-{number}"
            answer = self.pending(key)
            start = threading.Barrier(2, timeout=10)
            errors = []

            def arrival():
                try:
                    start.wait()
                    messages.handle(self.root, "deliver", answer)
                except Exception as exc:  # pragma: no cover - reported below
                    errors.append(exc)

            def recovery():
                try:
                    start.wait()
                    late_reply.sweep(self.root)
                except Exception as exc:  # pragma: no cover - reported below
                    errors.append(exc)

            with self.at(60):
                threads = [threading.Thread(target=arrival), threading.Thread(target=recovery)]
                for thread in (threads if number % 2 else threads[::-1]):
                    thread.start()
                for thread in threads:
                    thread.join(20)
            self.assertEqual(errors, [])
            self.assertEqual(self.calls.count(answer["id"]), 1, key)
            self.sweep(900)
            self.assertEqual(self.calls.count(answer["id"]), 1, key)
            self.assertEqual(late_reply.status(self.root, key)["state"], "delivered", key)

    def test_two_sweeps_at_once_check_a_pending_row_once(self):
        self.dispatch_delay = 0.05
        answer = self.pending("m01-dual")
        start = threading.Barrier(2, timeout=10)

        def recovery():
            start.wait()
            late_reply.sweep(self.root)

        with self.at(60):
            threads = [threading.Thread(target=recovery) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(20)
        self.assertEqual(self.calls, [answer["id"]])
        self.assertEqual(late_reply.status(self.root, "m01-dual")["state"], "delivered")

    def test_an_unknown_submission_after_recovery_is_never_submitted_again(self):
        self.outcome = ("submission_unknown", {"route": "codex_queue", "reason": "ack_lost", "next": "check_same_id"})
        answer = self.pending("m01-unknown")
        self.sweep(60)
        self.assertEqual(self.calls, [answer["id"]])
        for seconds in (120, 900, 3600):
            self.sweep(seconds)
        with self.at(3700):
            messages.handle(self.root, "deliver", answer)  # the same envelope again
            self.assertTrue(late_reply.resume(self.root, "m01-unknown", 30))  # msg wait --reply-to: no re-arm
            late_reply.wait_ended(self.root, "m01-unknown", got_reply=False)
        self.sweep(3800)
        self.assertEqual(self.calls, [answer["id"]])
        view = late_reply.status(self.root, "m01-unknown")
        self.assertEqual((view["state"], view["outcome"], view["next"]), ("unknown", "submission_unknown",
                                                                          "check_same_id"))

    def test_an_unknown_submission_by_an_arrival_while_pending_is_not_resubmitted_by_sweep(self):
        self.outcome = ("submission_unknown", {"route": "codex_queue", "reason": "ack_lost", "next": "check_same_id"})
        answer = self.pending("m01-unknown2")
        with self.at(30):
            self.assertEqual(messages.handle(self.root, "deliver", answer)["late_reply_wake"]["state"], "unknown")
        for seconds in (60, 900, 3600):
            self.sweep(seconds)
        self.assertEqual(self.calls, [answer["id"]])


class EntryAndRearmTests(RecheckBase):
    def test_normal_paths_are_unchanged(self):
        answer = self.exchange("m01-ok")
        with self.at(5):
            ended = late_reply.wait_ended(self.root, "m01-ok", got_reply=False)
        self.assertEqual((ended["state"], ended["outcome"], self.calls), ("delivered", "queued_to_codex",
                                                                          [answer["id"]]))
        # A wait that ends before its reply: plain 'ended', the usual note, and the arrival wakes once.
        messages.handle(self.root, "deliver", {
            "id": "m01-later", "from": "station", "to": "station", "kind": "message", "text": "question",
            "sender_endpoint": SENDER, "recipient_identity": REPLIER,
            "reply_endpoint": {"device": "station", "channel": "tool_result", "request_id": "m01-later"}})
        late_reply.register(self.root, "m01-later", SENDER, peer="station", wait_seconds=30, expected_sender=REPLIER)
        with self.at(5):
            ended = late_reply.wait_ended(self.root, "m01-later", got_reply=False)
        self.assertEqual(ended["state"], "ended")
        self.assertNotIn("outcome", ended)
        self.assertIn("reminds this chat once", ended["note"])
        self.assertIsNone(self.raw("m01-later")["outcome"])
        later = self.answer("m01-later")
        with self.at(10):
            self.assertEqual(messages.handle(self.root, "deliver", later)["late_reply_wake"]["state"], "delivered")
        self.assertEqual(self.calls, [answer["id"], later["id"]])
        self.sweep(900)
        self.assertEqual(len(self.calls), 2)

    def test_msg_wait_reply_to_rearms_a_pending_or_given_up_row_and_checks_again_once(self):
        answer = self.exchange("m01-rearm")
        with self.at(5), self.mailbox(-1):
            late_reply.wait_ended(self.root, "m01-rearm", got_reply=False)
        for step in range(1, 6):
            self.sweep(5 + step * 60, failures=-1)
        self.assertEqual(late_reply.status(self.root, "m01-rearm")["outcome"], late_reply.CHECK_GAVE_UP)
        with self.at(1000):
            self.assertTrue(late_reply.resume(self.root, "m01-rearm", 30))
            view = late_reply.status(self.root, "m01-rearm")
            self.assertEqual(view["state"], "waiting")
            self.assertNotIn("outcome", view)  # the resumed wait reads the mailbox itself
            self.assertEqual(self.sweep(1000), [])  # a waiting row is left to its wait
            ended = late_reply.wait_ended(self.root, "m01-rearm", got_reply=False)  # it did not return the reply
        self.assertEqual((ended["state"], self.calls), ("delivered", [answer["id"]]))
        # A resumed wait that returns the reply leaves nothing to wake.
        second = self.exchange("m01-rearm2")
        with self.at(5), self.mailbox(1):
            late_reply.wait_ended(self.root, "m01-rearm2", got_reply=False)
        with self.at(20):
            self.assertTrue(late_reply.resume(self.root, "m01-rearm2", 30))
            self.assertEqual(late_reply.wait_ended(self.root, "m01-rearm2", got_reply=True)["state"], "answered")
        self.sweep(900)
        self.assertNotIn(second["id"], self.calls)

    def test_an_arrival_check_that_raises_leaves_the_row_for_sweep(self):
        messages.handle(self.root, "deliver", {
            "id": "m01-arr", "from": "station", "to": "station", "kind": "message", "text": "question",
            "sender_endpoint": SENDER, "recipient_identity": REPLIER,
            "reply_endpoint": {"device": "station", "channel": "tool_result", "request_id": "m01-arr"}})
        late_reply.register(self.root, "m01-arr", SENDER, peer="station", wait_seconds=30, expected_sender=REPLIER)
        with self.at(5):
            late_reply.wait_ended(self.root, "m01-arr", got_reply=False)  # nothing arrived yet
        answer = self.answer("m01-arr")
        with self.at(10), patch.object(late_reply, "_matches",
                                       side_effect=sqlite3.OperationalError("database is locked")):
            self.assertNotIn("late_reply_wake", messages.handle(self.root, "deliver", answer))
        self.assertEqual(self.calls, [])
        view = late_reply.status(self.root, "m01-arr")
        self.assertEqual((view["outcome"], view["reason"]), (late_reply.CHECK_PENDING, "arrival_check_failed"))
        for seconds in (60, 900):
            self.sweep(seconds)
        self.assertEqual(self.calls, [answer["id"]])


class LostWithoutMarkerScanTests(RecheckBase):
    """Round 2 (M01-C1): a wake lost where no marker could be written is found by sweep()'s throttled scan."""

    def arrive_while_ledger_locked(self, key, mode):
        answer = self.ended_before_reply(key)
        with self.at(10), self.ledger_lock(mode):
            result = messages.handle(self.root, "deliver", answer)
        self.assertNotIn("late_reply_wake", result)  # on_arrival could neither claim nor mark the row
        self.assertEqual(self.calls, [])
        self.assertEqual((self.raw(key)["state"], self.raw(key)["outcome"]), ("ended", None))
        with REAL_DATABASE(self.root, write=False) as db:
            self.assertIsNone(db.execute("SELECT read_at FROM messages WHERE id=?", (answer["id"],)).fetchone()[0])
        return answer

    def assert_woken_once_by_the_next_sweep(self, key, answer):
        self.sweep(20)  # the first local msg command after the lock cleared
        self.assertEqual(self.calls, [answer["id"]])
        view = late_reply.status(self.root, key)
        self.assertEqual((view["state"], view["outcome"], view["reply_id"]), ("delivered", "queued_to_codex",
                                                                              answer["id"]))
        for seconds in (90, 900, 3600):
            self.sweep(seconds)
        with self.at(3700):
            self.assertNotIn("late_reply_wake", messages.handle(self.root, "deliver", answer))  # same envelope again
        self.sweep(3800)
        self.assertEqual(self.calls, [answer["id"]])

    def test_an_arrival_while_the_ledger_is_exclusively_locked_is_woken_once_by_the_scan(self):
        answer = self.arrive_while_ledger_locked("m01-x", "EXCLUSIVE")  # checker's a6
        self.assert_woken_once_by_the_next_sweep("m01-x", answer)

    def test_an_arrival_while_the_ledger_is_write_locked_is_woken_once_by_the_scan(self):
        answer = self.arrive_while_ledger_locked("m01-w", "IMMEDIATE")  # checker's a7
        self.assert_woken_once_by_the_next_sweep("m01-w", answer)

    def test_a_lock_that_outlasts_the_rechecks_is_woken_once_after_it_clears(self):
        answer = self.exchange("m01-long")  # checker's e2: a lock spell of about a minute
        with self.at(5), self.mailbox(-1):
            late_reply.wait_ended(self.root, "m01-long", got_reply=False)
        for seconds in (21, 37, 53):
            self.sweep(seconds, failures=-1)
        self.assertEqual(late_reply.status(self.root, "m01-long")["outcome"], late_reply.CHECK_GAVE_UP)
        self.assertEqual(self.calls, [])
        for seconds in (69, 85, 300, 3600):  # the lock cleared at about 60 s
            self.sweep(seconds)
        self.assertEqual(self.calls, [answer["id"]])
        self.assertEqual(late_reply.status(self.root, "m01-long")["state"], "delivered")

    def test_a_reply_the_wait_returned_is_not_woken_when_resume_could_not_rearm_the_row(self):
        # (1) pending marker (checker's g2) and (2) a plain 'ended' row whose arrival wake was lost: in main.py's order
        # msg wait --reply-to runs resume (here it cannot write), the wait itself, then wait_ended.
        pending = self.exchange("m01-g2")
        with self.at(5), self.mailbox(1):
            late_reply.wait_ended(self.root, "m01-g2", got_reply=False)
        plain = self.arrive_while_ledger_locked("m01-g2p", "IMMEDIATE")
        for key, answer in (("m01-g2", pending), ("m01-g2p", plain)):
            with self.at(12):
                with self.ledger_lock("IMMEDIATE"):
                    self.assertFalse(late_reply.resume(self.root, key, 30))
                got = messages.handle(self.root, "wait", {"reply_to": key, "timeout": 0, "substantive_only": True})
                self.assertEqual(got["message"]["id"], answer["id"])  # the chat has the reply (still unread)
                ended = late_reply.wait_ended(self.root, key, got_reply=True)
            self.assertEqual(ended["state"], "answered", key)
            self.assertNotIn("outcome", ended)
        for seconds in (60, 900, 3600):
            self.sweep(seconds)
        self.assertEqual(self.calls, [])

    def test_the_scan_reads_the_mailbox_at_most_once_a_minute_and_only_for_owed_rows(self):
        self.exchange("m01-t0")
        with self.at(5):
            late_reply.wait_ended(self.root, "m01-t0", got_reply=False)  # woken at once: nothing left to scan
        self.assertEqual(len(self.calls), 1)
        self.sweep(100)
        self.assertEqual(self.reads, 0)  # no 'ended' row: no mailbox read at all
        self.ended_before_reply("m01-t1")  # a plain 'ended' row, no reply yet
        for seconds in (200, 210, 259):
            self.sweep(seconds)
        self.assertEqual(self.reads, 1)  # one scan query in this minute
        self.sweep(260)
        self.assertEqual(self.reads, 2)
        self.sweep(400, failures=1)  # the scan's query fails (mailbox busy) ...
        self.assertEqual((self.injected, self.reads), (1, 3))
        self.sweep(410)  # ... and is not retried on every command
        self.assertEqual(self.reads, 3)
        self.sweep(460)
        self.assertEqual(self.reads, 4)
        self.assertEqual(len(self.calls), 1)
        self.assertTrue((self.root / "state" / late_reply.SCAN_NAME).is_file())

    def test_scans_and_a_repeated_arrival_racing_on_a_lost_wake_wake_once(self):
        self.dispatch_delay = 0.05
        for number in range(6):
            key = f"m01-scanrace-{number}"
            answer = self.ended_before_reply(key)
            with self.at(10), patch.object(late_reply, "on_arrival", return_value=None):  # the wake was lost
                messages.handle(self.root, "deliver", answer)
            start = threading.Barrier(3, timeout=10)
            errors = []

            def run(job):
                try:
                    start.wait()
                    job()
                except Exception as exc:  # pragma: no cover - reported below
                    errors.append(exc)

            jobs = [lambda: late_reply.sweep(self.root), lambda: late_reply.sweep(self.root),
                    lambda: messages.handle(self.root, "deliver", answer)]
            with self.at(100 + number * 100):  # a new minute: the scan is due in each round
                threads = [threading.Thread(target=run, args=(job,)) for job in (jobs if number % 2 else jobs[::-1])]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(20)
            self.assertEqual(errors, [])
            self.assertEqual(self.calls.count(answer["id"]), 1, key)
            self.assertEqual(late_reply.status(self.root, key)["state"], "delivered", key)
        self.sweep(5000)
        self.assertEqual(len(self.calls), 6)

    def test_an_unknown_submission_by_the_scan_is_never_submitted_again(self):
        self.outcome = ("submission_unknown", {"route": "codex_queue", "reason": "ack_lost", "next": "check_same_id"})
        answer = self.arrive_while_ledger_locked("m01-su", "IMMEDIATE")
        self.sweep(20)
        self.assertEqual(self.calls, [answer["id"]])
        for seconds in (90, 900, 3600):
            self.sweep(seconds)
        with self.at(3700):
            messages.handle(self.root, "deliver", answer)  # the same envelope again
            self.assertTrue(late_reply.resume(self.root, "m01-su", 30))  # msg wait --reply-to: no re-arm
            late_reply.wait_ended(self.root, "m01-su", got_reply=False)
        self.sweep(3800)
        self.assertEqual(self.calls, [answer["id"]])
        view = late_reply.status(self.root, "m01-su")
        self.assertEqual((view["state"], view["outcome"], view["next"]), ("unknown", "submission_unknown",
                                                                          "check_same_id"))


class ScanWindowTests(RecheckBase):
    """Scan window: pages by (at, rowid) with a numeric cursor in the stamp; per-row failures; the stamp's upkeep."""

    def lost(self, key):
        """A plain 'ended' row whose reply arrived while on_arrival could not act (the wake was lost)."""
        answer = self.ended_before_reply(key)
        with self.at(10), patch.object(late_reply, "on_arrival", return_value=None):
            messages.handle(self.root, "deliver", answer)
        self.assertEqual((self.raw(key)["state"], self.raw(key)["outcome"]), ("ended", None))
        return answer

    def newer_plain_rows(self, like, count):
        """`count` plain 'ended' rows newer than every other row, with no reply (waits that simply got none)."""
        with closing(late_reply._db(self.root)) as db, db:
            for number in range(count):
                db.execute("INSERT INTO late_replies SELECT ?,peer,fallback,expected_sender,created,wait_until,state,"
                           "reply_id,outcome,detail,? FROM late_replies WHERE request_id=?",
                           (f"m01-newer-{number}", self.t0 + 6 + number / 1000, like))

    def newer_unmatched_replies(self, count):
        """`count` newer plain 'ended' rows, each with an unread reply that came from another chat (never matched)."""
        other = dict(REPLIER, session="10000000-0000-4000-8000-000000000009")
        for number in range(count):
            key = f"m01-other-{number}"
            self.original(key)
            late_reply.register(self.root, key, SENDER, peer="station", wait_seconds=30, expected_sender=REPLIER)
            with self.at(6):
                self.assertNotIn("outcome", late_reply.wait_ended(self.root, key, got_reply=False))
            stray = dict(self.answer(key), sender_endpoint=other)
            self.assertNotIn("late_reply_wake", messages.handle(self.root, "deliver", stray))

    def stamp(self):
        return self.root / "state" / late_reply.SCAN_NAME

    def scans(self, first, count):
        for step in range(count):
            self.sweep(first + step * (late_reply.SCAN_SECONDS + 1))

    def test_a_lost_wake_behind_a_full_page_of_newer_rows_is_woken_once_by_the_next_page(self):
        answer = self.lost("m01-page")
        self.newer_plain_rows("m01-page", late_reply.SCAN_ROWS)
        self.sweep(100)  # the first page: SCAN_ROWS newer rows, none owed
        self.assertEqual(self.calls, [])
        cursor = json.loads(self.stamp().read_bytes())  # two numbers only: (at, rowid) of the last row examined
        self.assertEqual([type(value) for value in cursor], [float, int])
        self.assertNotIn(b"m01", self.stamp().read_bytes())
        self.sweep(161)  # the next page reaches it
        self.assertEqual(self.calls, [answer["id"]])
        self.assertEqual(late_reply.status(self.root, "m01-page")["state"], "delivered")
        self.scans(222, 5)  # wraps to the newest page and on: never again
        with self.at(3700):
            self.assertNotIn("late_reply_wake", messages.handle(self.root, "deliver", answer))
        self.assertEqual(self.calls, [answer["id"]])

    def test_a_lost_wake_behind_a_full_count_of_unmatched_replies_is_woken_once_by_the_next_scan(self):
        answer = self.lost("m01-lookups")
        self.newer_unmatched_replies(late_reply.SCAN_LOOKUPS)
        with patch.object(late_reply, "_arrived_reply", wraps=late_reply._arrived_reply) as lookups:
            self.sweep(100)  # SCAN_LOOKUPS unmatched replies use up this scan's lookups
            self.assertEqual((self.calls, lookups.call_count), ([], late_reply.SCAN_LOOKUPS))
            self.sweep(161)  # the next scan continues below them
        self.assertEqual(self.calls, [answer["id"]])
        self.scans(222, 5)
        self.assertEqual(self.calls, [answer["id"]])  # the other chats' replies are never woken here
        self.assertEqual({self.raw(f"m01-other-{n}")["state"] for n in range(late_reply.SCAN_LOOKUPS)}, {"ended"})

    def test_a_row_whose_lookup_always_raises_does_not_hold_up_the_rows_after_it(self):
        answer = self.lost("m01-after")  # older
        bad = self.ended_before_reply("m01-bad")  # newer than m01-after, also owed
        with closing(late_reply._db(self.root)) as db, db:
            db.execute("UPDATE late_replies SET at=? WHERE request_id='m01-bad'", (self.t0 + 6,))
        with self.at(10), patch.object(late_reply, "on_arrival", return_value=None):
            messages.handle(self.root, "deliver", bad)
        real, raised = late_reply._arrived_reply, []

        def lookup(root, row):
            if row["request_id"] == "m01-bad":
                raised.append(row["request_id"])
                raise ValueError("a row that cannot be read")
            return real(root, row)

        with patch.object(late_reply, "_arrived_reply", lookup):
            self.sweep(100)
            self.assertEqual((self.calls, len(raised)), ([answer["id"]], 1))  # passed over, the scan went on
            self.scans(161, 3)
        self.assertEqual(self.calls, [answer["id"]])
        self.assertEqual(len(raised), 4)  # one lookup per scan, no faster
        self.assertEqual(self.raw("m01-bad")["state"], "ended")
        self.sweep(1000)  # once it can be read, it is woken once as well
        self.assertEqual(self.calls, [answer["id"], bad["id"]])

    def test_a_busy_mailbox_ends_the_scan_and_that_row_comes_first_in_the_next_one(self):
        older = self.lost("m01-older")
        busy = self.lost("m01-busy")
        with closing(late_reply._db(self.root)) as db, db:
            db.execute("UPDATE late_replies SET at=? WHERE request_id='m01-busy'", (self.t0 + 5.5,))
        self.newer_plain_rows("m01-older", late_reply.SCAN_ROWS)  # page 1; m01-busy and m01-older are on page 2
        real, failed = late_reply._arrived_reply, []

        def lookup(root, row):
            if row["request_id"] == "m01-busy" and not failed:
                failed.append(1)
                raise sqlite3.OperationalError("database is locked")
            return real(root, row)

        with patch.object(late_reply, "_arrived_reply", lookup):
            self.sweep(100)  # page 1
            cursor = self.stamp().read_bytes()
            self.sweep(161)  # page 2: busy at its first owed row, the scan ends there
            self.assertEqual((self.calls, failed), ([], [1]))
            self.assertEqual(self.stamp().read_bytes(), cursor)  # the cursor did not move past it
            self.sweep(222)  # the same page again: both woken
        self.assertEqual(sorted(self.calls), sorted([busy["id"], older["id"]]))
        self.scans(283, 5)
        self.assertEqual(sorted(self.calls), sorted([busy["id"], older["id"]]))

    def test_with_nothing_owed_the_stamp_is_left_alone_so_a_wake_lost_next_is_scanned_at_once(self):
        self.exchange("m01-now")
        with self.at(5):
            late_reply.wait_ended(self.root, "m01-now", got_reply=False)  # woken at once: nothing owed
        self.sweep(100)
        self.assertFalse(self.stamp().exists())  # no candidate row: no stamp written
        answer = self.ended_before_reply("m01-next")
        with self.at(110), patch.object(late_reply, "on_arrival", return_value=None):
            messages.handle(self.root, "deliver", answer)
        self.sweep(120)  # 20 s after the last scan, which found nothing owed
        self.assertEqual(self.calls, ["m01-now-answer", answer["id"]])
        self.assertTrue(self.stamp().is_file())

    def test_an_empty_broken_or_stale_stamp_starts_from_the_newest_page(self):
        (self.root / "state").mkdir(exist_ok=True)
        for number, content in enumerate((b"", b"not a cursor", b'["m01-x", 3]', b"[1.0, 1]", b"[1e400, 2]", b"x" * 200)):
            key = f"m01-stamp-{number}"
            answer = self.lost(key)
            self.stamp().write_bytes(content)  # an empty stamp is the round-2 format
            os.utime(self.stamp(), (self.t0, self.t0))
            self.sweep(100 + number * 100)
            self.assertEqual(self.calls[-1:], [answer["id"]], content)
        self.assertEqual(len(self.calls), 6)


class RecoveryEntryCliTests(P4Base):
    """A letter sent with msg send --wait-reply whose waiting process died; the first recovery check fails. msg status
    reports the pending check, the next local msg command (src/cli/main.py recovery entry) re-checks and the xdev
    hook reminds the waiting chat once."""

    def inbox(self):
        return self.cli(["msg", "inbox", "--as-client", "claude", "--as-session", CHAT_B])  # any local msg command

    def test_msg_status_reports_the_pending_check_and_a_local_msg_command_wakes_once(self):
        self.enable()
        self.start(pid=790)
        with patch.object(late_reply, "wait_ended", return_value=None):  # the waiting process died before it
            self.ask("m01-cli")
        self.assertNotIn("late_reply_wake", self.answer("m01-cli", "m01-cli-a"))  # its wait was to return it
        with closing(late_reply._db(self.root)) as db, db:
            db.execute("UPDATE late_replies SET wait_until = wait_until - 1000 WHERE request_id='m01-cli'")
        with patch.object(late_reply, "_arrived_reply", side_effect=sqlite3.OperationalError("database is locked")):
            self.inbox()
        late = self.cli(["msg", "status", "m01-cli", "--as-client", "claude", "--as-session", CHAT])["late_reply"]
        self.assertEqual((late["state"], late["outcome"], late["reason"], late["next"]),
                         ("ended", late_reply.CHECK_PENDING, "reply_lookup_failed", "recheck_on_next_msg"))
        before = self.pulse().read_bytes()
        self.inbox()  # within RECHECK_SECONDS: no recheck yet
        self.assertEqual(self.pulse().read_bytes(), before)
        with closing(late_reply._db(self.root)) as db, db:  # the failed check was a minute ago
            db.execute("UPDATE late_replies SET at = at - 60 WHERE request_id='m01-cli'")
        self.inbox()
        self.assertNotEqual(self.pulse().read_bytes(), before)
        self.inbox()
        self.assertNotIn("late_reply_wake", self.answer("m01-cli", "m01-cli-b"))
        late = self.cli(["msg", "status", "m01-cli", "--as-client", "claude", "--as-session", CHAT])["late_reply"]
        self.assertEqual((late["state"], late["outcome"], late["reply_id"]),
                         ("delivered", "hook_signal_written", "m01-cli-a"))
        self.assertEqual(self.notices("m01-cli-a"), 1)  # one hook reminder for this reply
        self.assertEqual(self.notices("m01-cli-b"), 0)


class Review11LedgerTests(RecheckBase):
    """No schema change: a ledger written by review.10/11 opens and recovers as before."""

    def r11_insert(self, db, key, *, state, wait_until, outcome=None, detail=None, reply_id=None, at=None,
                   expected=REPLIER):
        fallback = late_reply.fallback_endpoint(SENDER)
        db.execute("INSERT INTO late_replies VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                   (key, "station", json.dumps(fallback, sort_keys=True), json.dumps(expected, sort_keys=True),
                    self.t0, wait_until, state, reply_id, outcome, detail, self.t0 if at is None else at))

    def test_rows_review11_left_plain_ended_with_an_unread_reply_are_woken_once(self):
        """Round 2 (checker's f1): review.11 lost these wakes (its wait_ended or sweep lookup raised) and left the rows
        plain 'ended', like rows whose reply had simply not come. The scan wakes only the owed ones, once."""
        stuck, others = ("r11-stuck", "r11-overdue-fail"), ("r11-answered", "r11-read", "r11-recalled",
                                                            "r11-stranger", "r11-old")
        replies = {}
        for key in stuck + others + ("r11-noreply",):
            self.original(key)
        for key in stuck + others:  # all arrived while review.11 still waited (no ledger yet: nothing reacts)
            replies[key] = self.answer(key)
            messages.handle(self.root, "deliver", replies[key])
        messages.handle(self.root, "receipt", {"id": replies["r11-read"]["id"], "reader_endpoint": SENDER})
        self.assertTrue(mail_lifecycle.apply(self.root, {"op": "recall", "id": replies["r11-recalled"]["id"],
                                                         "actor": REPLIER})["ok"])
        (self.root / "state").mkdir(exist_ok=True)
        with closing(sqlite3.connect(self.root / "state" / late_reply.DB_NAME)) as db, db:
            db.execute(R11_DDL)
            for key in stuck + ("r11-read", "r11-recalled", "r11-noreply"):
                self.r11_insert(db, key, state="ended", wait_until=self.t0 + 45, at=self.t0 + 5)
            self.r11_insert(db, "r11-answered", state="answered", wait_until=self.t0 + 45, at=self.t0 + 5)
            self.r11_insert(db, "r11-stranger", state="ended", wait_until=self.t0 + 45, at=self.t0 + 5,
                            expected=dict(REPLIER, session="10000000-0000-4000-8000-000000000003"))
            self.r11_insert(db, "r11-old", state="ended", wait_until=self.t0 - late_reply.KEEP_SECONDS,
                            at=self.t0 - late_reply.KEEP_SECONDS)  # older than the ledger keeps rows
        self.sweep(600)  # the first local msg command of the fixed version
        self.assertEqual(sorted(self.calls), sorted(replies[key]["id"] for key in stuck))
        for key in stuck:
            self.assertEqual(late_reply.status(self.root, key)["state"], "delivered", key)
        for seconds in (700, 900, 3600):
            self.sweep(seconds)
        with self.at(3700):
            for key in stuck + ("r11-answered", "r11-stranger"):
                messages.handle(self.root, "deliver", replies[key])  # the same envelopes again
        self.sweep(3800)
        self.assertEqual(sorted(self.calls), sorted(replies[key]["id"] for key in stuck))
        self.assertEqual({key: self.raw(key)["state"] for key in others + ("r11-noreply",)},
                         {"r11-answered": "answered", "r11-read": "ended", "r11-recalled": "ended",
                          "r11-stranger": "ended", "r11-old": "ended", "r11-noreply": "ended"})

    def test_the_schema_is_unchanged(self):
        self.assertEqual(late_reply._DDL, R11_DDL)

    def test_a_review11_ledger_is_read_swept_and_woken_once(self):
        for key in ("r11-wait", "r11-ended", "r11-done", "r11-unknown"):
            self.original(key)
        (self.root / "state").mkdir(exist_ok=True)
        with closing(sqlite3.connect(self.root / "state" / late_reply.DB_NAME)) as db, db:
            db.execute(R11_DDL)
            self.r11_insert(db, "r11-wait", state="waiting", wait_until=self.t0 + 45)
            self.r11_insert(db, "r11-ended", state="ended", wait_until=self.t0 + 45)
            self.r11_insert(db, "r11-done", state="delivered", wait_until=self.t0 + 45, outcome="queued_to_codex",
                            detail=json.dumps({"route": "codex_queue", "status": "queued"}),
                            reply_id="r11-done-answer")
            self.r11_insert(db, "r11-unknown", state="unknown", wait_until=self.t0 + 45,
                            outcome="submission_unknown", reply_id="r11-unknown-answer",
                            detail=json.dumps({"route": "codex_queue", "reason": "x", "next": "check_same_id"}))
        waiting = self.answer("r11-wait")
        messages.handle(self.root, "deliver", waiting)  # arrives during the wait: the wait was to return it
        self.assertEqual(late_reply.status(self.root, "r11-ended")["state"], "ended")
        self.assertNotIn("outcome", late_reply.status(self.root, "r11-ended"))
        self.assertEqual(late_reply.for_letter(self.root, "r11-done-answer")["state"], "delivered")
        for seconds in (600, 900):
            self.sweep(seconds)
        self.assertEqual(self.calls, [waiting["id"]])  # the overdue wait, once
        ended = self.answer("r11-ended")
        with self.at(1000):
            for _ in range(2):
                messages.handle(self.root, "deliver", ended)
            for key in ("r11-done", "r11-unknown"):
                messages.handle(self.root, "deliver", self.answer(key))
        self.sweep(2000)
        self.assertEqual(self.calls, [waiting["id"], ended["id"]])
        self.assertEqual(late_reply.status(self.root, "r11-unknown")["state"], "unknown")
        with closing(sqlite3.connect(self.root / "state" / late_reply.DB_NAME)) as db:
            columns = [r[1] for r in db.execute("PRAGMA table_info(late_replies)").fetchall()]
        self.assertEqual(columns, R11_COLUMNS)


if __name__ == "__main__":
    unittest.main()
