"""Contend on the actual mailbox SQLite lock at the two pre-notification boundaries."""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import sqlite3
import unittest
from unittest.mock import patch

from src.runtime import wake_recovery as wake
from tests import test_wake_recovery as fixture


class RecoveryContention(unittest.TestCase):
    setUp = fixture.WakeRecovery.setUp
    letter = fixture.WakeRecovery.letter

    @contextmanager
    def contention(self, mid, point, *, old_schema=False, simultaneous_acceptance=False):
        notice = self.letter(mid)
        self.assertTrue(wake.remember(self.root, notice, fixture.REJECTED, route="local")["scheduled"])
        if old_schema:
            with closing(wake._open(self.root)) as db, db:
                db.execute("ALTER TABLE wakes DROP COLUMN unwritten_token")
        mailbox = self.root / "state" / "messages.sqlite3"
        connect = sqlite3.connect
        reserve = wake.reserve_admission
        def fast_connect(path, *args, **kwargs):
            if path == mailbox:
                kwargs["timeout"] = 0.03
            return connect(path, *args, **kwargs)
        with closing(connect(mailbox)) as blocker:
            def contend(*args, **kwargs):
                if point == "reserve":
                    blocker.execute("BEGIN IMMEDIATE")
                result = reserve(*args, **kwargs)
                if point == "verify":
                    self.assertIsNotNone(result[0])
                    if simultaneous_acceptance:
                        existing = wake.remember(self.root, notice, fixture.QUEUED, route="local")
                        self.assertEqual(existing["status"], "suppressed")
                    blocker.execute("BEGIN IMMEDIATE")
                return result
            with patch.object(sqlite3, "connect", side_effect=fast_connect), \
                    patch.object(wake, "_ready", return_value=True), \
                    patch.object(wake.sessions, "notify", return_value=fixture.QUEUED) as notify:
                with patch.object(wake, "reserve_admission", side_effect=contend):
                    observed = wake.recover(self.root, mid, route="local")
                yield observed, blocker, notify

    def test_before_reservation_and_after_owned_reservation_retry_only_the_original(self):
        for point in ("reserve", "verify"):
            mid = "lock-" + point
            with self.subTest(point=point), self.contention(mid, point) as (result, blocker, notify):
                self.assertEqual(result["status"], "pending")
                self.assertEqual(wake.next_due(self.root), self.now + 5)
                self.assertEqual(wake.tick(self.root, route="local")["processed"], 0)
                self.assertEqual(wake.recover(self.root, mid, route="local")["status"], "pending")
                self.now += 5
                self.assertEqual(wake.tick(self.root, route="local")["items"][0]["status"], "pending")
                later = wake.next_due(self.root)
                self.assertGreaterEqual(later, self.now + 5)
                self.assertEqual(wake.tick(self.root, route="local")["processed"], 0)
                notify.assert_not_called()
                blocker.rollback()
                self.now = later
                result = wake.recover(self.root, mid, route="local")
                self.assertEqual(result["status"], "wake_accepted")
                self.assertEqual(wake.recover(self.root, mid, route="local")["status"], "wake_accepted")
                self.assertEqual(notify.call_count, 1)
                self.assertEqual(notify.call_args.args[1]["id"], mid)

    def test_old_ledger_keeps_the_private_owner_without_exposing_it(self):
        mid = "old-schema"
        with self.contention(mid,"verify",old_schema=True) as (result, blocker, notify):
            self.assertEqual(result["status"], "pending")
            with closing(wake._open(self.root)) as db:
                owner = db.execute("SELECT unwritten_token FROM wakes WHERE id=?", (mid,)).fetchone()[0]
            self.assertTrue(owner)
            for public in (result, wake.schedule(self.root,mid,route="local"), wake.recover(self.root,mid,route="local")):
                self.assertNotIn(owner, str(public))
            blocker.rollback()
            self.now += 5
            self.assertEqual(wake.recover(self.root,mid,route="local")["status"],"wake_accepted")
            notify.assert_called_once()

    def test_deferred_cleanup_cannot_release_a_competing_owner_or_acceptance(self):
        for accepted in (False,True):
            mid = "other-" + str(accepted)
            with self.subTest(accepted=accepted), self.contention(mid,"verify") as (result, blocker, notify):
                self.assertEqual(result["status"],"pending")
                blocker.rollback()
                state = "accepted" if accepted else "reserved"
                with blocker:
                    blocker.execute("UPDATE host_admissions SET token='different-owner',state=?,placement='next_turn' "
                                    "WHERE seq=(SELECT seq FROM messages WHERE id=?)", (state,mid))
                self.now += 5
                observed = wake.recover(self.root,mid,route="local")
                self.assertEqual(observed["status"],"wake_accepted" if accepted else "pending")
                record = blocker.execute("SELECT token,state FROM host_admissions WHERE seq=(SELECT seq FROM messages WHERE id=?)",
                                         (mid,)).fetchone()
                self.assertEqual(record,("different-owner",state))
                notify.assert_not_called()

    def test_lock_past_the_window_never_revives_a_letter(self):
        mid = "window-ended"
        with self.contention(mid,"verify") as (result, blocker, notify):
            self.assertTrue(result["scheduled"])
            self.now += wake.WINDOW + 5
            self.assertEqual(wake.tick(self.root,route="local")["items"][0]["status"],"expired")
            self.assertIsNone(wake.next_due(self.root))
            with closing(wake._open(self.root)) as journal, journal:
                wake._prune_wakes(self.root,journal,self.now)
                self.assertIsNotNone(journal.execute("SELECT unwritten_token FROM wakes WHERE id=?", (mid,)).fetchone()[0])
            blocker.rollback()
            self.assertEqual(wake.recover(self.root,mid,route="local")["status"],"expired")
            # The next normal mailbox event can remove the proven-unused
            # reservation and the expired journal material, without any host.
            received = datetime.fromtimestamp(self.now,timezone.utc).isoformat(timespec="milliseconds")
            with patch.object(wake.messages,"_timestamp",return_value=received):
                fresh = self.letter("new-mail")
            self.assertTrue(wake.remember(self.root,fresh,fixture.REJECTED,route="local")["scheduled"])
            self.assertIsNone(wake.schedule(self.root,mid,route="local"))
            self.assertIsNone(blocker.execute("SELECT state FROM host_admissions WHERE seq=(SELECT seq FROM messages WHERE id=?)",
                                              (mid,)).fetchone())
            notify.assert_not_called()

    def test_a_new_authorized_gate_can_clear_only_the_recorded_unused_token(self):
        mid = "same-identity"
        with self.contention(mid,"verify") as (result, blocker, notify):
            self.now += wake.WINDOW+5
            self.assertEqual(wake.tick(self.root,route="local")["items"][0]["status"], "expired")
            blocker.rollback()
            token, state = wake.reserve_admission(self.root,mid,source="local")
            self.assertEqual(state,"reserved")
            self.assertIsNotNone(token)
            self.assertEqual(wake.reserve_admission(self.root,mid,source="github"),(None,"reserved"))
            wake.finish_admission(self.root,mid,token,"not_submitted")
            notify.assert_not_called()

    def test_parallel_suppression_wins_while_the_owned_nonwrite_can_be_cleaned(self):
        mid = "parallel-suppression"
        with self.contention(mid, "verify", simultaneous_acceptance=True) as (result, blocker, notify):
            self.assertEqual(result["status"], "suppressed")
            self.assertIsNone(wake.next_due(self.root))
            blocker.rollback()
            owner = blocker.execute("SELECT token FROM host_admissions WHERE seq=(SELECT seq FROM messages WHERE id=?)",
                                    (mid,)).fetchone()[0]
            self.assertTrue(wake._known_unwritten(self.root, mid, owner))
            self.assertEqual(wake.reserve_admission(self.root, mid, source="local"), (None, "unknown"))
            self.assertIsNone(blocker.execute("SELECT state FROM host_admissions").fetchone())
            notify.assert_not_called()

    def test_busy_error_from_inside_notify_keeps_unknown(self):
        notice = self.letter("host-entered")
        wake.remember(self.root,notice,fixture.REJECTED,route="local")
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE marker(n)")
            db.execute("INSERT INTO marker VALUES (1)")
            cursor = db.execute("SELECT n FROM marker")
            with self.assertRaises(sqlite3.OperationalError) as caught:
                db.execute("DROP TABLE marker")
            cursor.close()
        with patch.object(wake, "_ready", return_value=True), \
                patch.object(wake.sessions, "notify", side_effect=caught.exception) as notify:
            self.assertEqual(wake.recover(self.root,notice["id"],route="local")["status"], "wake_unconfirmed")
            self.now += 600
            self.assertEqual(wake.tick(self.root,route="local")["processed"], 0)
            self.assertEqual(notify.call_count, 1)
