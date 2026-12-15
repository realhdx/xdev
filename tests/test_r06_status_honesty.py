"""R06 (D124): the sender's status must not over-claim a wake, and a Claude recipient's feedback must name workable
alternatives.

Requirement (verbatim): 发件方状态不得说过头：事后才读（启动补提醒、有人提醒）不得报 woken=true，须区分实时叫醒、
启动补提醒、事后才读；Claude 收件的反馈须给出可行替代路，不再只写到 Desktop 激活（D124）.

Rule pinned here: woken=true only when the receiver reported a realtime reminder that this letter's arrival caused
(recorded cause 'arrival', with route and time) and nothing shows the chat failed to take it up (read within
TAKE_UP_SECONDS, not reminded again before the read). Startup reminders are reminded_on_next_start, cwd-backlog and
swept-up claims reminded_later (both woken=false), a late or missing take-up 'unconfirmed' with both times, an
admission with an unverified placement or without its time 'unconfirmed'. Each counter-example of the R06 check
(CE1-CE3, B3, E, F4, F5 and the C3 feedback cases) has its own test, next to the must-keep cases.

Every scenario drives the real functions (send / hook entry / waiter / read / msg status) in a temporary xdev root
through the existing test bases (no real xdev root, no Claude profile, no network).

Repair round 2 (RefuteRound2Tests, PipeNoteFeedbackTests): the independent check refute1 found a reply sent without
msg read hours after a realtime reminder (B1), a wait hook started by a turn's Stop claiming a letter that was already
waiting (B2), an unverified pipe note with no alternatives in msg status (B3) and an engine-exited letter still shown
as such after its startup reminder (I1); each has a regression test there, with the optional O3/O4 items.

Repair round 3 (RefuteRound3PipeTests, RefuteRound3OfflineTests, RefuteRound3AdmissionTests): the independent check
refute2 found a Claude pipe note admitted to the transcript and never read still reported woken=true hours later, with
no alternatives (N1), a wait hook still alive after its chat closed claiming a letter that then showed woken=true
(N2), and a portable host's original_session admission reported woken=true however late it was read (I1).

Repair round 4 (RefuteRound4SweptByPipeTests, RefuteRound4SweepTests, RefuteRound4RuleTests): the independent check
refute3 found an older letter whose own FileChanged claim lost the mailbox lock reported woken=true when the signal of
a newer letter, already taken by the pipe route, claimed it (B1, its p03/p04); h09, h20 and h21 are pinned beside it,
with the optional items O1, O2, O4, O5 and O7 and the reminder order O3.

Repair round 5 (RefuteRound5MirrorTests, RefuteRound5MirrorPipeTests, RefuteRound5TakeUpTests): the independent check
refute4 found the mirror of B1, the newest letter recorded as an arrival when a signal written for an older letter
claimed it after its own claim was lost (X1, its m01/m02/m05/m06, with the control m03), and current-turn admissions
reported woken=true however late they were taken up, or while still unread (X2, its a01). The must-keep cases above
now hold inside their condition: a current-turn admission is true only when taken up within the 120 s window.
"""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

try:
    from test_claude_wake_routes import WakeRouteBase, CHAT, SENDER, original_ids
    from test_claude_pipe_route import PipeRouteBase
    from test_reception_consent import ReceptionBase
    import test_wake_source_queued as Q
except ImportError:  # pragma: no cover - loaded as tests.<name>
    from tests.test_claude_wake_routes import WakeRouteBase, CHAT, SENDER, original_ids
    from tests.test_claude_pipe_route import PipeRouteBase
    from tests.test_reception_consent import ReceptionBase
    from tests import test_wake_source_queued as Q
from src.adapters import (claude, claude_file_hook as hook, claude_hook_state as hs, claude_pipe_route as route,
                          claude_wake_waiter, delivery_contract, official_channel, recipe_guidance, sessions)
from src.cli import contact as cli_contact
from src.runtime import mail_contact, mail_control, mail_lifecycle, reception_consent as rc, wake_source

SIX_HOURS = 6 * 3600
SOON = "2026-12-10T01:00:30+00:00"       # 30 s after Q.QUEUED_AT (round 5: inside the 120 s take-up window)
IN_WINDOW = "2026-12-10T01:01:00+00:00"  # 60 s after Q.QUEUED_AT
# R06 fix-all (Codex 10:37/10:47): what a real send records around its admission, on one clock for a local route. The
# send starts (mail_contact.before_send's first issued time) 2 s before the admission ACK it stamps (Q.QUEUED_AT); the
# letter reached the recipient mailbox in between (a status observation always carries that received_at with read_at).
STARTED_AT = "2026-12-10T00:59:58.000+00:00"   # 2 s before Q.QUEUED_AT
RECEIVED_AT = "2026-12-10T00:59:59.000+00:00"  # 1 s before Q.QUEUED_AT


def _shift(text, seconds):
    return (datetime.fromisoformat(text) - timedelta(seconds=seconds)).isoformat(timespec="milliseconds")


class Local(WakeRouteBase):
    def outcome(self, mid, as_of=None):
        if as_of is None:
            return self.status(mid)["recipient_wake_outcome"]
        with patch.object(mail_contact, "now", return_value=as_of):
            return self.status(mid)["recipient_wake_outcome"]

    def close_chat(self, pid):
        self.live_pids.pop(pid, None)
        self.host = None

    def waiter_check(self, event="SessionStart", source="resume", max_life=2.0):
        """The resident wait hook (its first check is due at start), as _dispatch_hook runs it for --wait-mail."""
        payload = {"hook_event_name": event, "session_id": CHAT, "transcript_path": str(self.transcript())}
        if event == "SessionStart":
            payload["source"] = source
        else:
            payload["stop_hook_active"] = False
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.slot)}):
            code, reminder, post = claude_wake_waiter.run(self.root, self.slot, payload, poll=0.05,
                                                          max_life=max_life)
        if post:
            post()
        return code, original_ids(reminder)

    def busy_mailbox(self):
        """The mailbox lock is held while a bounded (deadline) claim runs: that claim loses (the CE3 precondition)."""
        real = hook._mailbox_db

        def busy(root, *, write=True, timeout=2.0, deadline=None):
            if deadline is not None:
                raise sqlite3.OperationalError("database is locked")
            return real(root, write=write, timeout=timeout, deadline=deadline)
        return patch.object(hook, "_mailbox_db", side_effect=busy)

    def lose_watch(self):
        """The chat changed directory after its watch was supplied (watch_lost_after_cd)."""
        supply_at = hs.read_supply(self.root, self.pulse_key())["at"]
        later = datetime.fromtimestamp(supply_at + 1.5, timezone.utc).isoformat().replace("+00:00", "Z")
        with self.transcript().open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "user", "cwd": str(self.tmp / "elsewhere"), "timestamp": later}) + "\n")

    def causes(self, mid):
        with closing(sqlite3.connect(self.root / "state" / "messages.sqlite3")) as db:
            return db.execute("SELECT a.route, c.cause FROM claude_hook_announcements a JOIN "
                              "claude_hook_announcement_causes c USING(session, seq, route, instance) "
                              "WHERE a.message_id=? ORDER BY a.at, a.rowid", (mid,)).fetchall()

    def age(self, mid, seconds):
        """Move this letter's arrival and its announcements `seconds` into the past (the chat reads it later)."""
        with closing(sqlite3.connect(self.root / "state" / "messages.sqlite3")) as db, db:
            seq, received = db.execute("SELECT seq, received_at FROM messages WHERE id=?", (mid,)).fetchone()
            db.execute("UPDATE messages SET received_at=? WHERE seq=?", (_shift(received, seconds), seq))
            db.execute("UPDATE claude_hook_announcements SET at=at-? WHERE seq=?", (seconds, seq))
            db.execute("UPDATE claude_hook_announcement_causes SET at=at-?, arrived_at=arrived_at-? WHERE seq=?",
                       (seconds, seconds, seq))

    def pick(self, out, *keys):
        return {k: out.get(k) for k in keys}


# ---------------------------------------------------------------- must keep: realtime stays true

class MustKeepRealtimeTests(Local):
    def test_file_changed_at_arrival_then_read_is_woken_with_route_and_time(self):
        self.enable()
        self.start(pid=900)
        self.send("r06-a")
        self.assertEqual(self.file_changed()[0], 2)
        self.read("r06-a")
        out = self.outcome("r06-a")
        self.assertEqual(self.pick(out, "woken", "reason", "wake_route", "wake_source"),
                         {"woken": True, "reason": "woken_realtime", "wake_route": "file-changed",
                          "wake_source": "receiver_announcement_ledger"})
        self.assertTrue(out["announced_at"])
        self.assertEqual(self.causes("r06-a"), [("file-changed", "arrival")])

    def test_realtime_unread_inside_the_window_stays_true(self):
        self.enable()
        self.start(pid=901)
        self.send("r06-au")
        self.assertEqual(self.file_changed()[0], 2)
        out = self.outcome("r06-au")
        self.assertEqual((out["woken"], out["reason"], out["wake_route"]),
                         (True, "woken_realtime_unread", "file-changed"))

    def test_wait_hook_claim_at_arrival_is_realtime(self):
        # A wait hook already running (started by a turn's Stop) claims a letter as it arrives. Round 2: before, this
        # test sent the letter first and started the waiter afterwards; that claim is now reminded_later (B2 below).
        self.enable("--claude-wait-hook", "on")
        self.start(pid=902)
        box = {}
        worker = threading.Thread(target=lambda: box.update(result=self.waiter_check(event="Stop", max_life=20.0)))
        worker.start()
        self.wait_for(lambda: self.lease().get("token"))  # the waiter has started (and taken its lease)
        self.send("r06-wh")
        worker.join(30)
        self.assertFalse(worker.is_alive())
        code, ids = box["result"]
        self.assertEqual((code, ids), (2, ["r06-wh"]))
        self.read("r06-wh")
        out = self.outcome("r06-wh")
        self.assertEqual((out["woken"], out["reason"], out["wake_route"]), (True, "woken_realtime", "wait-hook"))
        self.assertEqual(self.causes("r06-wh"), [("wait-hook", "arrival")])

    def test_startup_backlog_then_read_is_next_start_with_time(self):
        self.enable()
        self.start(pid=903)
        self.send("r06-ns")
        self.start(pid=904)
        self.start(pid=904, backlog=True, source="startup")
        self.read("r06-ns")
        out = self.outcome("r06-ns")
        self.assertEqual(self.pick(out, "woken", "reason", "wake_route"),
                         {"woken": False, "reason": "reminded_on_next_start", "wake_route": "startup-backlog"})
        self.assertTrue(out["announced_at"])

    def test_read_with_no_announcement_is_read_without_wake(self):
        self.enable()
        self.start(pid=905)
        self.send("r06-rw")
        self.read("r06-rw")  # someone told the chat to check its mail
        out = self.outcome("r06-rw")
        self.assertEqual((out["woken"], out["reason"]), (False, "read_without_wake"))


# ---------------------------------------------------------------- counter-examples: later reminders are not wakes

class LaterReminderTests(Local):
    def test_CE1_wait_hook_claim_at_session_start_is_a_startup_reminder(self):
        for waiter_first in (True, False):
            with self.subTest(waiter_first=waiter_first):
                mid = "r06-ce1w" if waiter_first else "r06-ce1b"
                self.enable("--claude-wait-hook", "on")
                self.start(pid=910)
                self.close_chat(910)  # the chat was closed when the letter came
                sent = self.send(mid)
                self.assertEqual(sent["native_attempt"]["error_code"], "CLAUDE_HOOK_ENGINE_EXITED")
                self.start(pid=911, source="resume")
                if waiter_first:
                    self.assertEqual(self.waiter_check()[1], [mid])
                    self.start(pid=911, backlog=True, source="resume")
                else:
                    self.start(pid=911, backlog=True, source="resume")
                    self.waiter_check()
                self.read(mid)
                out = self.outcome(mid)
                self.assertEqual((out["woken"], out["reason"]), (False, "reminded_on_next_start"))
                self.assertEqual(out["wake_route"], "wait-hook" if waiter_first else "startup-backlog")
                self.assertTrue(out["announced_at"])

    def test_CE2_cwd_backlog_hours_later_is_reminded_later(self):
        self.enable()
        self.start(pid=912, cwd=str(self.tmp / "proj"))
        self.lose_watch()
        sent = self.send("r06-ce2")
        self.assertEqual(sent["native_attempt"]["listener_state"], "watch_lost_after_cd")
        code, _, reminder, _ = self.cwd_changed(str(self.tmp / "other"), backlog=True)
        self.assertEqual(original_ids(reminder), ["r06-ce2"])
        unread = self.outcome("r06-ce2")
        self.assertEqual(self.pick(unread, "woken", "reason", "wake_route", "reminder_cause"),
                         {"woken": False, "reason": "reminded_later", "wake_route": "cwd-backlog",
                          "reminder_cause": "cwd_backlog"})
        self.read("r06-ce2")
        out = self.outcome("r06-ce2")
        self.assertEqual(self.pick(out, "woken", "reason", "wake_route", "reminder_cause"),
                         {"woken": False, "reason": "reminded_later", "wake_route": "cwd-backlog",
                          "reminder_cause": "cwd_backlog"})
        self.assertTrue(out["announced_at"])

    def test_CE3_an_older_letter_swept_up_by_a_later_letters_signal_is_reminded_later(self):
        self.enable()
        self.start(pid=913)
        self.close_chat(913)
        self.send("r06-ce3a")
        self.start(pid=914, source="resume")
        real = hook._mailbox_db

        def busy(root, *, write=True, timeout=2.0, deadline=None):
            if deadline is not None:
                raise sqlite3.OperationalError("database is locked")
            return real(root, write=write, timeout=timeout, deadline=deadline)

        with patch.object(hook, "_mailbox_db", side_effect=busy):  # the startup backlog check lost the lock
            self.start(pid=914, backlog=True, source="resume")
        time.sleep(0.05)
        self.send("r06-ce3b")
        code, _, reminder, _ = self.file_changed()
        self.assertEqual(sorted(original_ids(reminder)), ["r06-ce3a", "r06-ce3b"])
        self.read("r06-ce3a")
        self.read("r06-ce3b")
        swept = self.outcome("r06-ce3a")
        self.assertEqual(self.pick(swept, "woken", "reason", "wake_route", "reminder_cause"),
                         {"woken": False, "reason": "reminded_later", "wake_route": "file-changed",
                          "reminder_cause": "swept_up"})
        own = self.outcome("r06-ce3b")  # the letter whose arrival caused the claim stays a realtime wake
        self.assertEqual((own["woken"], own["reason"]), (True, "woken_realtime"))

    def test_B3_realtime_not_taken_up_then_restart_reminder_then_read_is_unconfirmed_with_all_routes(self):
        self.enable()
        self.start(pid=915)
        self.send("r06-b3")
        self.assertEqual(self.file_changed()[0], 2)
        self.start(pid=916)
        _, _, reminder = self.start(pid=916, backlog=True, source="startup")
        self.assertIn("r06-b3", reminder)
        self.read("r06-b3")
        out = self.outcome("r06-b3")
        self.assertEqual(self.pick(out, "woken", "reason", "wake_route", "reminded_again_route"),
                         {"woken": "unconfirmed", "reason": "realtime_reminder_not_taken_up",
                          "wake_route": "file-changed", "reminded_again_route": "startup-backlog"})
        self.assertTrue(out["announced_at"] and out["reminded_again_at"])
        self.assertEqual([(r["route"], r["cause"]) for r in out["wake_routes"]],
                         [("file-changed", "arrival"), ("startup-backlog", "startup")])

    def test_E_realtime_then_read_hours_later_is_unconfirmed_with_both_times(self):
        self.enable()
        self.start(pid=917)
        self.send("r06-e")
        self.assertEqual(self.file_changed()[0], 2)
        self.age("r06-e", SIX_HOURS)
        unread = self.outcome("r06-e")
        self.assertEqual((unread["woken"], unread["reason"], unread["wake_route"]),
                         ("unconfirmed", "realtime_reminder_unread", "file-changed"))
        self.assertTrue(unread["announced_at"] and unread["checked_at"])
        status = self.status("r06-e")
        self.assertIn("realtime_reminder_unread", status["follow_up"]["confirmed"])
        self.read("r06-e")
        out = self.outcome("r06-e")
        self.assertEqual((out["woken"], out["reason"], out["wake_route"]),
                         ("unconfirmed", "realtime_read_late", "file-changed"))
        gap = datetime.fromisoformat(out["read_at"]) - datetime.fromisoformat(out["announced_at"])
        self.assertGreater(gap.total_seconds(), SIX_HOURS - 60)

    def test_older_ledger_rows_without_a_cause_are_judged_conservatively(self):
        self.enable()
        self.start(pid=918)
        self.send("r06-old")
        self.assertEqual(self.file_changed()[0], 2)
        self.send("r06-old-ns")
        self.start(pid=919, backlog=True, source="resume")
        with closing(sqlite3.connect(self.root / "state" / "messages.sqlite3")) as db, db:
            db.execute("DROP TABLE claude_hook_announcement_causes")  # rows written by an older xdev
        self.read("r06-old")
        self.read("r06-old-ns")
        out = self.outcome("r06-old")
        self.assertEqual((out["woken"], out["reason"], out["wake_route"]),
                         ("unconfirmed", "wake_cause_unrecorded", "file-changed"))
        self.assertEqual(self.outcome("r06-old-ns")["reason"], "reminded_on_next_start")


# ---------------------------------------------------------------- the receiver's report to senders (v1 / v2)

class ReportTests(Local):
    actor = {"device": "station", "client": "codex", "session": SENDER}

    def report(self, mid, query):
        return mail_lifecycle.apply(self.root, {"op": "status", "id": mid, "actor": self.actor, "operation_id": query})

    def test_an_older_sender_gets_no_route_for_a_later_reminder_and_the_route_for_a_realtime_wake(self):
        self.enable()
        self.start(pid=920, cwd=str(self.tmp / "proj"))
        self.lose_watch()
        self.send("r06-v1-cwd")
        self.cwd_changed(str(self.tmp / "other"), backlog=True)
        self.read("r06-v1-cwd")
        later = self.report("r06-v1-cwd", wake_source.QUERY)
        mail_control.checked_result(dict(later), "r06-v1-cwd")
        self.assertEqual(later["wake_source"], {"announced": True, "signal_recorded": True})
        v2 = self.report("r06-v1-cwd", wake_source.QUERY_V2)
        mail_control.checked_result(dict(v2), "r06-v1-cwd")
        self.assertEqual([(a["route"], a["cause"]) for a in v2["wake_source"]["announcements"]],
                         [("cwd-backlog", "cwd_backlog")])
        self.assertTrue(v2["wake_source"]["observed_at"])
        # An older sender's own rule on that v1 report (route-only, first_route missing) cannot say woken=true.
        sub = {"native_attempt": {"error_code": "CLAUDE_HOOK_SIGNAL_WRITTEN"}}
        obs = {"ok": True, "scope": "recipient_mailbox", "wake_source": later["wake_source"]}
        self.assertIsNot(hs.refine_outcome({"woken": True, "reason": "already_read"}, "read", sub,
                                           observation=obs)["woken"], True)
        self.start(pid=921)
        self.send("r06-v1-rt")
        self.assertEqual(self.file_changed()[0], 2)
        self.read("r06-v1-rt")
        realtime = self.report("r06-v1-rt", wake_source.QUERY)["wake_source"]
        self.assertEqual((realtime["first_route"], realtime["routes"]), ("file-changed", ["file-changed"]))
        self.assertLessEqual(set(realtime), set(wake_source.KEYS))

    def test_the_v2_report_is_checked_strictly(self):
        good = {"announced": True, "signal_recorded": True, "first_route": "file-changed",
                "first_announced_at": "2026-12-14T00:00:00.000+00:00", "routes": ["file-changed"],
                "announcements": [{"route": "file-changed", "at": "2026-12-14T00:00:00.000+00:00", "cause": "arrival"}],
                "observed_at": "2026-12-14T00:00:30.000+00:00"}
        self.assertEqual(wake_source.check(dict(good)), good)
        item = good["announcements"][0]
        for bad in ({"cause": "telepathy"}, {"route": "pager"}, {"at": "yesterday"}, {"at": "2026-12-14T00:00:00"},
                    {"extra": 1}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                wake_source.check({**good, "announcements": [{**item, **bad}]})
        with self.assertRaises(ValueError):
            wake_source.check({**good, "announcements": [item] * (hs.ANNOUNCEMENTS_MAX + 1)})
        with self.assertRaises(ValueError):
            wake_source.check({**good, "observed_at": "now"})

    def test_classify_rules_on_synthetic_reports(self):
        t0 = "2026-12-14T00:00:00.000+00:00"
        t = lambda s: (datetime.fromisoformat(t0) + timedelta(seconds=s)).isoformat(timespec="milliseconds")
        # observed after the last reminder; an earlier one is a contradictory report (wake_report_inconsistent)
        view = lambda *items, observed=None: {"announced": True, "observed_at": observed or t(max(i[1] for i in items) + 30),
                                               "announcements": [{"route": r, "at": t(s), "cause": c}
                                                                 for r, s, c in items]}
        cases = [
            # (items, state, read_at, received_at, expected woken, reason)
            ((("file-changed", 1, "arrival"),), "read", t(20), t(0), True, "woken_realtime"),
            ((("file-changed", 1, "arrival"),), "read", t(400), t(0), "unconfirmed", "realtime_read_late"),
            ((("file-changed", 300, "arrival"),), "read", t(310), t(0), False, "reminded_later"),  # outside window
            ((("wait-hook", 1, "startup"),), "read", t(5), t(0), False, "reminded_on_next_start"),
            ((("file-changed", 1, "swept_up"),), "read", t(5), t(0), False, "reminded_later"),
            ((("cwd-backlog", 1, "unrecorded"),), "read", t(5), t(0), False, "reminded_later"),
            ((("startup-backlog", 1, "unrecorded"),), "read", t(5), t(0), False, "reminded_on_next_start"),
            ((("wait-hook", 1, "unrecorded"),), "read", t(5), t(0), "unconfirmed", "wake_cause_unrecorded"),
            ((("native-pipe", 1, "arrival"), ("native-pipe-admitted", 90, "swept_up")), "read", t(95), t(0),
             True, "woken_realtime"),
            ((("native-pipe", 1, "arrival"),), "read", t(5), t(0), None, None),  # claim alone is not a reminder
            # Round 4 (refute3 O3): only the first reminder can be the arrival's; a later one marked arrival is not.
            ((("startup-backlog", 1, "startup"), ("file-changed", 2, "arrival")), "read", t(5), t(0),
             False, "reminded_on_next_start"),
            ((("file-changed", 1, "swept_up"), ("wait-hook", 2, "arrival")), "read", t(5), t(0),
             False, "reminded_later"),
            ((("wait-hook", 1, "unrecorded"), ("file-changed", 2, "arrival")), "read", t(5), t(0),
             "unconfirmed", "wake_cause_unrecorded"),
        ]
        for items, state, read_at, received_at, woken, reason in cases:
            with self.subTest(items=items, read_at=read_at):
                got = hs.classify(view(*items), state, read_at=read_at, received_at=received_at)
                if reason is None:
                    self.assertIsNone(got)
                    continue
                self.assertEqual((got["woken"], got["reason"]), (woken, reason))
                self.assertTrue(got["announced_at"])
        unread = hs.classify(view(("file-changed", 1, "arrival"), observed=t(400)), "pending_wake", received_at=t(0))
        self.assertEqual((unread["woken"], unread["reason"], unread["checked_at"]),
                         ("unconfirmed", "realtime_reminder_unread", t(400)))
        fresh = hs.classify(view(("file-changed", 1, "arrival"), observed=t(60)), "pending_wake", received_at=t(0))
        self.assertEqual((fresh["woken"], fresh["reason"]), (True, "woken_realtime_unread"))

    def test_announcement_cause_rules(self):
        now = 1_000_000.0
        self.assertEqual(hs.announcement_cause("startup-backlog", now, now - 1), "startup")
        self.assertEqual(hs.announcement_cause("cwd-backlog", now, now - 1), "cwd_backlog")
        self.assertEqual(hs.announcement_cause("wait-hook", now, now - 5, startup_before=now - 1), "startup")
        self.assertEqual(hs.announcement_cause("wait-hook", now, now - 0.5, startup_before=now - 1), "arrival")
        # Round 2 (B2): a wait hook started by a turn's Stop finding a letter already waiting swept it up.
        self.assertEqual(hs.announcement_cause("wait-hook", now, now - 5, waiting_before=now - 1), "swept_up")
        self.assertEqual(hs.announcement_cause("wait-hook", now, now - 0.5, waiting_before=now - 1), "arrival")
        self.assertEqual(hs.announcement_cause("wait-hook", now, None, waiting_before=now - 1), "swept_up")
        self.assertEqual(hs.announcement_cause("file-changed", now, now - 1, newest=False), "swept_up")
        self.assertEqual(hs.announcement_cause("file-changed", now, now - 10, watch_since=(now - 5, "SessionStart")),
                         "startup")
        self.assertEqual(hs.announcement_cause("file-changed", now, now - 10, watch_since=(now - 5, "CwdChanged")),
                         "swept_up")
        self.assertEqual(hs.announcement_cause("file-changed", now, now - 1, watch_since=(now - 5, "SessionStart")),
                         "arrival")
        self.assertEqual(hs.announcement_cause("file-changed", now, now - 3600), "swept_up")
        self.assertEqual(hs.announcement_cause("file-changed", now, None), "swept_up")


# ---------------------------------------------------------------- admissions (F4, F5) and must-keep codex cases

def antigravity_native():
    return {"ok": True, "status": "admitted", "client": "antigravity", "session": "synthetic-chat",
            "message_id": "qw1-letter", "notice_id": "wake-xdev-000000000000000000000000",
            "delivery_scope": "original_session", "placement": "unverified", "delivery_mode": "queue",
            "model_status": "unverified", "native_write_confirmed": True, "native_api": "agentapi send-message",
            "admission_evidence": "native_original_session_notice",
            "native_notice": {"kind": "native_original_session_notice", "type": "USER_INPUT", "step_index": 7}}


# R06 (Codex 10:37/10:46): a fresh official Channels receipt carries its event's three receiver-clock times; the
# arrival is the letter's mailbox arrival. Shape of official_channel._observed's correlated branch.
CHANNEL_RECEIPT = {"ok": True, "status": "already_admitted", "admission_evidence": "official_channel_receipt_tool",
                   "read_status": "explicit_native_tool_receipt", "delivery_mode": "queue", "delivery": "queue",
                   "channel_received_at": Q.RECEIVED_AT, "channel_dispatched_at": "2026-12-10T00:59:59.600+00:00",
                   "channel_receipt_at": "2026-12-10T00:59:59.900+00:00", "model_status": "unverified"}


def submission_for(client, native, mode, *, started_at=Q.STARTED_AT, transport="local"):
    """started_at (R06 fix-all, Codex 10:37): the send's own start (mail_contact.before_send's first issued time), which
    the real send path passes to native_attempt; started_at=None is an older record without it: its admission is unconfirmed. transport:
    'local' shares one clock with the receiver; a remote route (ssh/direct) has two."""
    receipt = delivery_contract.acceptance(native, mode, sessions.descriptor(client))
    result = {"client": client, "requested_delivery_mode": mode, "delivery_mode": mode, "transport": transport,
              "session_notification": native, "delivery_receipt": receipt}
    attempt = mail_contact.native_attempt(result, observed_at=Q.QUEUED_AT,
                                          **({"started_at": started_at} if started_at else {}))
    return {"id": "qw1-letter", "client": client, "session_status": native.get("status"),
            "session_accepted": receipt["scope"] in ("current_turn", "next_turn", "original_session"),
            "delivery_receipt": {"scope": receipt["scope"]}, "native_attempt": attempt}


class AdmissionTests(unittest.TestCase):
    def test_F4_unverified_placement_is_unconfirmed_admitted_or_read(self):
        sub = submission_for("antigravity", antigravity_native(), "queue")
        self.assertEqual(sub["native_attempt"]["placement"], "unverified")
        unread = Q.verdict("accepted", sub)
        self.assertEqual((unread["woken"], unread["reason"], unread["admitted_at"]),
                         ("unconfirmed", "admitted_placement_unverified", Q.QUEUED_AT))
        for state in ("read", "replied"):
            out = Q.verdict(state, sub)
            self.assertEqual((out["woken"], out["reason"]), ("unconfirmed", "read_wake_source_unverified"), state)
            self.assertNotIn("wake_source", out)

    def test_F5_admitted_without_an_accepted_attempt_and_time_is_unconfirmed(self):
        native = {"ok": False, "status": "requires_activation", "client": "antigravity", "send_attempted": False,
                  "error_code": "ANTIGRAVITY_SIDECAR_NOT_ACTIVE", "delivery_scope": "original_session",
                  "placement": "unverified"}
        sub = submission_for("antigravity", native, "queue")
        out = Q.verdict("accepted", sub)
        self.assertEqual((out["woken"], out["reason"]), ("unconfirmed", "admission_time_unreported"))
        self.assertIsNot(Q.verdict("read", sub)["woken"], True)
        # The same through a recovery admission the receiver recorded (host_placement), for a Claude chat.
        attempt = {"transport": "local", "client": "claude", "status": "requires_activation",
                   "error_code": "CLAUDE_REQUIRES_ACTIVATION", "diagnostic_code": "session_offline",
                   "outcome": "unconfirmed", "stage": "mailbox", "observed_at": "2026-12-10T01:00:00+00:00"}
        claude_sub = {"id": "rc1", "client": "claude", "inbox_status": "received",
                      "session_status": "requires_activation", "native_attempt": attempt}
        obs = {"ok": True, "id": "rc1", "scope": "recipient_mailbox", "received_at": "2026-12-10T01:00:00+00:00",
               "host_placement": "original_session"}
        from src.runtime.delivery_status import summarize
        state = summarize(claude_sub, observation=obs)["state"]
        res = {"id": "rc1", "delivery": {"state": state, "record": {}}, "recipient_observation": obs,
               "queried_at": "2026-12-10T05:00:00+00:00",
               "dispatch": {"submission": claude_sub, "recipient": {"device": "station", "client": "claude",
                                                                    "session": CHAT}, "intent": "request_reply"}}
        cli_contact._guide_letter(res, SimpleNamespace(action="status", transport="local"))
        self.assertEqual(state, "accepted")
        self.assertEqual(res["recipient_wake_outcome"]["reason"], "admission_time_unreported")

    def test_must_keep_codex_current_turn_and_queue_rules(self):
        # R06 round 5 (refute4 X2): the must-keep holds only inside its condition, a take-up within 120 s of the
        # current-turn admission. This test pinned "read 4 minutes after the admission = true" before; that read is
        # now unconfirmed (admitted_read_late), and a read 60 s after it stays true.
        read = Q.verdict("read", Q.IMMEDIATE, read_at=IN_WINDOW, queried_at=IN_WINDOW)
        self.assertEqual((read["woken"], read["reason"], read["announced_at"]), (True, "admitted_then_read", Q.QUEUED_AT))
        unread = Q.verdict("accepted", Q.IMMEDIATE, queried_at=SOON)
        self.assertEqual((unread["woken"], unread["reason"]), (True, "admitted"))
        self.assertEqual(Q.verdict("read", Q.IMMEDIATE)["reason"], "admitted_read_late")
        for submission in (Q.QUEUED, Q.ALREADY_QUEUED):  # QW1
            self.assertEqual(Q.verdict("read", submission)["woken"], "unconfirmed")
        self.assertEqual(Q.verdict("read", Q.HOOK, Q.announced("file-changed", cause=None))["reason"],
                         "wake_cause_unrecorded")


# ---------------------------------------------------------------- C3: Claude feedback names workable alternatives

class AlternativesMixin:
    def assert_alternatives(self, result, *, hook_set_up=False, wait_hook=True, mid=None):
        follow = result["follow_up"]
        options = [o["option"] for o in follow["alternatives"]]
        text = follow["next"]
        self.assertIn("chat_reads_mailbox", options)
        self.assertIn("keep_checking_same_id", options)
        self.assertIn("msg inbox --as-client claude --as-session " + CHAT, text)
        self.assertIn("--unread-only", text)
        self.assertIn("stays in the recipient mailbox", text)
        if mid:
            self.assertIn(f"xdev msg status {mid}", text)
        if hook_set_up:
            self.assertIn("file_hook_set_up", options)
            self.assertNotIn("enable a verified file-hook", text)
            self.assertIn("already set up" if "already set up" in text else "is set up", text)
        else:
            self.assertIn("enable_file_hook", options)
            self.assertIn("xdev ai --enable-claude-hook --claude-home", text)
        if wait_hook:
            self.assertIn("enable_wait_hook", options)
            self.assertIn("--claude-wait-hook on", text)
        if "next_action" in result:
            self.assertEqual(result["next_action"], text)


class ConsentFeedbackTests(AlternativesMixin, ReceptionBase):
    def plain_send(self, mid):
        argv = ["msg", "send", "--to", "station", "--client", "claude", "--session", CHAT, "--id", mid,
                "--text", f"Body {mid}", "--queue", "--from-client", "codex", "--from-session", SENDER,
                "--return-client", "codex", "--return-session", SENDER, "--return-queue", "--intent", "request_reply"]
        return self.cli(argv)

    def test_G1d_consent_declined_no_hook_no_registration(self):
        rc.setup(self.root, by="install", choice="decline", product_version="t")
        self.slot = self.home(".rec/claude/accounts/557/config")
        self.transcript()
        sent = self.plain_send("r06-g1d")
        self.assertEqual(sent["delivery"]["state"], "pending_wake")
        self.assert_alternatives(sent, mid="r06-g1d")
        status = self.status("r06-g1d")
        self.assert_alternatives(status, mid="r06-g1d")
        for result in (sent, status):  # the address carried no profile: no local profile path is shown
            self.assertNotIn(str(self.slot), json.dumps(result["follow_up"]))
            self.assertIn("--claude-home <claude-config-dir>", result["follow_up"]["next"])
        native = sent["session_notification"]["next_action"]
        self.assertIn("--enable-claude-hook", native)
        self.assertIn("msg inbox --as-client claude --as-session " + CHAT, native)

    def test_G1e_consent_granted_but_the_chats_home_is_not_found(self):
        rc.setup(self.root, by="install", product_version="t")
        self.home(".rec/claude/accounts/558/config")
        sent = self.plain_send("r06-g1e")
        self.assert_alternatives(sent, mid="r06-g1e")
        self.assert_alternatives(self.status("r06-g1e"), mid="r06-g1e")

    def test_G1b_hook_set_up_by_this_send_and_the_second_letter(self):
        rc.setup(self.root, by="install", product_version="t")
        self.slot = self.home(".rec/claude/accounts/555/config")
        self.transcript()
        sent = self.send("r06-g1b")
        self.assertEqual(sent["session_notification"]["reception_setup"]["state"], "applied")
        for result in (sent, self.status("r06-g1b")):
            self.assert_alternatives(result, hook_set_up=True, mid="r06-g1b")
            self.assertNotIn("enable a verified file-hook", result["follow_up"]["next"])
            feedback = result["follow_up"].get("recipe_feedback")
            if feedback:
                self.assertEqual(feedback.get("alternate_route"), "file_hook_queue")
                self.assertFalse(any("no eligible alternate receiver" in line
                                     for line in feedback["inspection_checklist"]))
        second = self.send("r06-g1b-2")  # consent given, the chat has not restarted yet
        self.assertNotIn("reception_setup", second["session_notification"])
        for result in (second, self.status("r06-g1b-2")):
            self.assert_alternatives(result, hook_set_up=True, mid="r06-g1b-2")
            self.assertNotIn("enable a verified file-hook", result["follow_up"]["next"])


class HookStateFeedbackTests(AlternativesMixin, Local):
    def test_recipient_not_consuming_names_more_than_restart(self):
        self.enable()
        self.start(pid=930)
        self.send("r06-nc")
        future = (datetime.now(timezone.utc) + timedelta(seconds=200)).isoformat(timespec="milliseconds")
        with patch.object(mail_contact, "now", return_value=future):
            late = self.status("r06-nc")
        self.assertEqual(late["recipient_wake_outcome"]["reason"], "recipient_not_consuming")
        self.assertIn("Restarting or resuming", late["follow_up"]["next"])
        self.assert_alternatives(late, hook_set_up=True, mid="r06-nc")

    def test_engine_exited_and_watch_lost_still_name_alternatives(self):
        self.enable()
        self.start(pid=931)
        self.close_chat(931)
        sent = self.send("r06-exit")
        self.assertIn(cli_contact.ON_NEXT_START_WAKE_NEXT, sent["follow_up"]["next"])
        self.assert_alternatives(sent, hook_set_up=True)
        self.start(pid=932, cwd=str(self.tmp / "proj"))
        self.lose_watch()
        lost = self.send("r06-lost")
        self.assertIn("watch_lost_after_cd", lost["follow_up"]["next"])
        self.assert_alternatives(lost, hook_set_up=True)

    def test_a_watched_chat_inside_the_window_gets_no_alternatives(self):
        self.enable()
        self.start(pid=933)
        sent = self.send("r06-watch")
        self.assertEqual(sent["recipient_wake_outcome"]["reason"], "hook_signal_written")
        self.assertNotIn("alternatives", sent["follow_up"])


class FeedbackUnitTests(unittest.TestCase):
    def test_sender_feedback_keeps_the_alternate_route(self):
        full = recipe_guidance.feedback("claude", CHAT, "x", claude.BASELINE_RECIPE, "unverified-live-version",
                                        "host_contract_changed", alternate_route="file_hook_queue")
        public = recipe_guidance.signal(full)
        self.assertEqual(public["alternate_route"], "file_hook_queue")
        rebuilt = recipe_guidance.sender_feedback(public, "claude", CHAT, "x")
        self.assertEqual(rebuilt["alternate_route"], "file_hook_queue")
        self.assertFalse(any("no eligible alternate receiver" in line for line in rebuilt["inspection_checklist"]))
        self.assertTrue(any("file hook" in line for line in rebuilt["inspection_checklist"]))
        # An older receiver's signal has no alternate_route: the sender's own knowledge of the hook route counts.
        older = {k: v for k, v in public.items() if k != "alternate_route"}
        known = recipe_guidance.sender_feedback(older, "claude", CHAT, "x", alternate_route="file_hook_queue")
        self.assertFalse(any("no eligible alternate receiver" in line for line in known["inspection_checklist"]))
        plain = recipe_guidance.sender_feedback(older, "claude", CHAT, "x")
        self.assertTrue(any("no eligible alternate receiver" in line for line in plain["inspection_checklist"]))

    def test_alternatives_are_argument_lists(self):
        options, text = hs.claude_alternatives(CHAT, "m-1", claude_home="C:/p/config", status_args=["msg", "status", "m-1"])
        by = {o["option"]: o for o in options}
        self.assertEqual(by["enable_file_hook"]["args"], ["ai", "--enable-claude-hook", "--claude-home", "C:/p/config"])
        self.assertEqual(by["enable_wait_hook"]["args"][-2:], ["--claude-wait-hook", "on"])
        self.assertEqual(by["chat_reads_mailbox"]["args"], ["msg", "inbox", "--as-client", "claude", "--as-session",
                                                            CHAT, "--as-profile", "C:/p/config", "--unread-only"])
        self.assertEqual(by["keep_checking_same_id"]["args"], ["msg", "status", "m-1"])
        self.assertIn("resume_in_claude_desktop", by)
        set_up, _ = hs.claude_alternatives(CHAT, "m-1", hook="set_up", wait_hook="installed")
        self.assertEqual([o["option"] for o in set_up][:2], ["file_hook_set_up", "chat_reads_mailbox"])


# ---------------------------------------------------------------- repair round 2 (refute1 B1, B2, I1, O3, O4)

def _future(seconds):
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(timespec="milliseconds")


class RefuteRound2Tests(AlternativesMixin, Local):
    actor = {"device": "station", "client": "codex", "session": SENDER}

    def report(self, mid, query):
        return mail_lifecycle.apply(self.root, {"op": "status", "id": mid, "actor": self.actor, "operation_id": query})

    def reply(self, mid):
        return self.cli(["msg", "reply", mid, "--text", "answer", "--from-client", "claude", "--from-session", CHAT])

    def test_B1_reply_without_read_hours_after_a_realtime_reminder_is_unconfirmed(self):
        # refute1 B1 (H2/H2b): reminded at arrival, paused for 6 h, then the chat lists its inbox (the short letter
        # shows there) and answers with msg reply, never running msg read.
        self.enable()
        self.start(pid=960)
        self.send("r06-h2")
        self.assertEqual(self.file_changed()[0], 2)
        self.age("r06-h2", SIX_HOURS)
        with patch.object(official_channel, "_own_host", return_value=None):
            listing = self.cli(["msg", "inbox", "--as-client", "claude", "--as-session", CHAT, "--unread-only"])
        self.assertIn("Body r06-h2", json.dumps(listing, ensure_ascii=False))
        self.assertTrue(self.reply("r06-h2")["ok"])
        status = self.status("r06-h2")
        self.assertEqual(status["delivery"]["state"], "replied")
        out = status["recipient_wake_outcome"]
        self.assertEqual(self.pick(out, "woken", "reason", "wake_route"),
                         {"woken": "unconfirmed", "reason": "realtime_read_late", "wake_route": "file-changed"})
        gap = datetime.fromisoformat(out["replied_at"]) - datetime.fromisoformat(out["announced_at"])
        self.assertGreater(gap.total_seconds(), SIX_HOURS - 60)
        # A remote sender gets the chat's reply time in the v2 report and reaches the same verdict; an older (v1)
        # sender gets no route, so its route-only rule cannot say woken=true either.
        v2 = self.report("r06-h2", wake_source.QUERY_V2)
        mail_control.checked_result(dict(v2), "r06-h2")
        self.assertEqual(v2["wake_source"]["replied_at"], out["replied_at"])
        self.assertIsNone(v2["read_at"])
        sub = {"native_attempt": {"error_code": "CLAUDE_HOOK_SIGNAL_WRITTEN"}}
        remote = cli_contact._compute_wake_outcome("replied", sub, observation={
            "ok": True, "scope": "recipient_mailbox", "received_at": v2["received_at"], "wake_source": v2["wake_source"]})
        self.assertEqual((remote["woken"], remote["reason"]), ("unconfirmed", "realtime_read_late"))
        v1 = self.report("r06-h2", wake_source.QUERY)["wake_source"]
        self.assertNotIn("first_route", v1)
        # Without any reported take-up time (an older receiver), a reply is not taken as a prompt one either.
        v2_old = {k: v for k, v in v2["wake_source"].items() if k != "replied_at"}
        older = cli_contact._compute_wake_outcome("replied", sub, observation={
            "ok": True, "scope": "recipient_mailbox", "received_at": v2["received_at"], "wake_source": v2_old})
        self.assertEqual((older["woken"], older["reason"]), ("unconfirmed", "realtime_take_up_unreported"))

    def test_B1_a_prompt_reply_without_read_stays_a_realtime_wake(self):
        self.enable()
        self.start(pid=961)
        self.send("r06-h2c")
        self.assertEqual(self.file_changed()[0], 2)
        self.assertTrue(self.reply("r06-h2c")["ok"])
        out = self.status("r06-h2c")["recipient_wake_outcome"]
        self.assertEqual(self.pick(out, "woken", "reason", "wake_route", "wake_source"),
                         {"woken": True, "reason": "woken_realtime", "wake_route": "file-changed",
                          "wake_source": "receiver_announcement_ledger"})
        self.assertTrue(out["announced_at"] and out["replied_at"])

    def test_B1_take_up_rules_on_synthetic_reports(self):
        t0 = "2026-12-14T00:00:00.000+00:00"
        t = lambda s: (datetime.fromisoformat(t0) + timedelta(seconds=s)).isoformat(timespec="milliseconds")
        view = {"announced": True, "observed_at": t(30),
                "announcements": [{"route": "file-changed", "at": t(1), "cause": "arrival"}]}
        unknown = hs.classify(view, "replied", received_at=t(0))
        self.assertEqual((unknown["woken"], unknown["reason"]), ("unconfirmed", "realtime_take_up_unreported"))
        prompt = hs.classify({**view, "replied_at": t(20)}, "replied", received_at=t(0))
        self.assertEqual((prompt["woken"], prompt["reason"], prompt["replied_at"]), (True, "woken_realtime", t(20)))
        late = hs.classify({**view, "replied_at": t(500)}, "replied", received_at=t(0))
        self.assertEqual((late["woken"], late["reason"], late["replied_at"]), ("unconfirmed", "realtime_read_late", t(500)))
        # read promptly but replied late: the earlier take-up (the read) counts.
        both = hs.classify({**view, "replied_at": t(900)}, "replied", read_at=t(10), received_at=t(0))
        self.assertEqual((both["woken"], both["reason"]), (True, "woken_realtime"))
        # Taken up before the reminder was recorded: that reminder did not cause it.
        early = hs.classify({**view, "announcements": [{"route": "file-changed", "at": t(60), "cause": "arrival"}],
                             "replied_at": t(5)}, "replied", received_at=t(0))
        self.assertEqual((early["woken"], early["reason"], early["reminded_after"]["route"]),
                         (False, "read_without_wake", "file-changed"))
        self.assertEqual(wake_source.check({**view, "replied_at": t(20)})["replied_at"], t(20))
        with self.assertRaises(ValueError):
            wake_source.check({**view, "replied_at": "later"})

    def test_B2_stop_wait_hook_claiming_a_letter_that_came_while_the_chat_was_closed_is_reminded_later(self):
        # refute1 B2 (H1): closed at arrival; reopened, but the startup claim lost the mailbox lock; the first turn's
        # Stop starts the wait hook, which finds the letter already waiting.
        self.enable("--claude-wait-hook", "on")
        self.start(pid=962)
        self.close_chat(962)
        sent = self.send("r06-h1")
        self.assertEqual(sent["native_attempt"]["error_code"], "CLAUDE_HOOK_ENGINE_EXITED")
        self.start(pid=963, source="resume")
        with self.busy_mailbox():
            self.assertEqual(self.start(pid=963, backlog=True, source="resume")[0], 0)
        self.assertEqual(self.waiter_check(event="Stop"), (2, ["r06-h1"]))
        self.assertEqual(self.causes("r06-h1"), [("wait-hook", "swept_up")])
        expected = {"woken": False, "reason": "reminded_later", "wake_route": "wait-hook", "reminder_cause": "swept_up"}
        self.assertEqual(self.pick(self.outcome("r06-h1"), *expected), expected)
        self.read("r06-h1")
        self.assertEqual(self.pick(self.outcome("r06-h1"), *expected), expected)
        self.assertNotIn("first_route", self.report("r06-h1", wake_source.QUERY)["wake_source"])

    def test_B2_stop_wait_hook_after_an_unrelated_turn_is_reminded_later(self):
        # refute1 O2 (H1b): watch lost, no wait hook running when the letter came; an unrelated turn ends and the
        # Stop wait hook reminds the chat.
        self.enable("--claude-wait-hook", "on")
        self.start(pid=964, cwd=str(self.tmp / "proj"))
        self.lose_watch()
        self.send("r06-h1b")
        self.assertEqual(self.waiter_check(event="Stop"), (2, ["r06-h1b"]))
        self.read("r06-h1b")
        out = self.outcome("r06-h1b")
        self.assertEqual((out["woken"], out["reason"], out["reminder_cause"]), (False, "reminded_later", "swept_up"))

    def test_I1_engine_exited_then_reminded_at_restart_and_unread_names_that_reminder(self):
        self.enable()
        self.start(pid=966)
        self.close_chat(966)
        sent = self.send("r06-i1")
        self.assertEqual(sent["recipient_wake_outcome"]["reason"], "engine_exited")
        before = self.status("r06-i1")  # still closed: unchanged
        self.assertEqual(before["recipient_wake_outcome"]["reason"], "engine_exited")
        self.assertEqual(before["expected_change"], "wake_on_next_session_start")
        self.start(pid=967, source="resume")
        self.assertEqual(self.start(pid=967, backlog=True, source="resume")[0], 2)
        for as_of in (None, _future(3600)):
            with self.subTest(as_of=as_of):
                if as_of is None:
                    status = self.status("r06-i1")
                else:
                    with patch.object(mail_contact, "now", return_value=as_of):
                        status = self.status("r06-i1")
                out = status["recipient_wake_outcome"]
                self.assertEqual(self.pick(out, "woken", "reason", "wake_route"),
                                 {"woken": False, "reason": "reminded_on_next_start", "wake_route": "startup-backlog"})
                self.assertTrue(out["announced_at"])
                self.assertIn("reminded at its next session start", status["follow_up"]["confirmed"])
                self.assertIn(out["announced_at"], status["follow_up"]["confirmed"])
                self.assertNotIn("engine has exited", status["follow_up"]["confirmed"])
                self.assertEqual(status["expected_change"], "evidence_for_same_id")
                self.assert_alternatives(status, hook_set_up=True, mid="r06-i1")

    def test_O3_route_and_time_must_fit_an_arrival(self):
        t0 = "2026-12-14T00:00:00.000+00:00"
        t = lambda s: (datetime.fromisoformat(t0) + timedelta(seconds=s)).isoformat(timespec="milliseconds")
        view = lambda route, at, cause="arrival": {"announced": True, "observed_at": t(30), "announcements": [
            {"route": route, "at": t(at), "cause": cause}]}
        cwd = hs.classify(view("cwd-backlog", 5), "read", read_at=t(10), received_at=t(0))
        self.assertEqual((cwd["woken"], cwd["reason"], cwd["reminder_cause"]), (False, "reminded_later", "cwd_backlog"))
        start = hs.classify(view("startup-backlog", 5), "read", read_at=t(10), received_at=t(0))
        self.assertEqual((start["woken"], start["reason"]), (False, "reminded_on_next_start"))
        early = hs.classify(view("file-changed", -600), "read", read_at=t(-590), received_at=t(0))
        self.assertIsNot(early["woken"], True)

    def test_O4_the_receivers_activation_text_names_the_addressed_profile(self):
        receipt = {"client": "claude", "session": CHAT, "message_id": "m-1", "notice_id": "wake-xdev-0",
                   "model_status": "unverified"}
        with_profile = claude._activation(dict(receipt), "no_live_registration", "C:/p/config")["next_action"]
        self.assertIn(f"msg inbox --as-client claude --as-session {CHAT} --as-profile C:/p/config --unread-only",
                      with_profile)
        self.assertIn("--enable-claude-hook --claude-home C:/p/config", with_profile)
        plain = claude._activation(dict(receipt), "no_live_registration")["next_action"]
        self.assertIn(f"msg inbox --as-client claude --as-session {CHAT} --unread-only", plain)
        self.assertIn("--claude-home <claude-config-dir>", plain)


class PipeNoteFeedbackTests(AlternativesMixin, PipeRouteBase):
    def test_B3_an_unverified_pipe_note_not_taken_up_names_alternatives_after_the_window(self):
        # refute1 B3 (p4): hook enrolled but its listener not attested, pipe registered; the pipe writes its note at
        # once and the chat (quota-paused) does not take it up. No time constant is patched.
        self.enable()
        self.start(pid=None)
        self.register_pipe()
        self.mode()
        sent = self.send_letter("r06-pipe", queue=True)
        self.assertEqual(sent["session_notification"]["native_pipe"]["status"], "written_unverified")
        fresh = self.status("r06-pipe")
        out = fresh["recipient_wake_outcome"]
        self.assertEqual((out["woken"], out["reason"], out["wake_route"]),
                         ("unconfirmed", "pipe_notice_unverified", "native-pipe"))
        self.assertTrue(out["announced_at"])
        self.assertLessEqual(out["waited_seconds"], hs.TAKE_UP_SECONDS)
        self.assertNotIn("alternatives", fresh["follow_up"])  # within the window, as for a watched chat
        for seconds in (300, SIX_HOURS):
            with self.subTest(seconds=seconds):
                with patch.object(mail_contact, "now", return_value=_future(seconds)):
                    late = self.status("r06-pipe")
                out = late["recipient_wake_outcome"]
                self.assertEqual((out["woken"], out["reason"]), ("unconfirmed", "pipe_notice_unverified"))
                self.assertGreater(out["waited_seconds"], hs.TAKE_UP_SECONDS)
                self.assertIn("still not read", late["follow_up"]["confirmed"])
                self.assert_alternatives(late, hook_set_up=True, mid="r06-pipe")


# ---------------------------------------------------------------- repair round 3 (refute2 N1, N2, I1)

_REAL_TIME = time.time


class _ReceiverClock:
    """claude_hook_state's time module moved `offset` seconds ahead (the receiver's clock in notice_view)."""

    def __init__(self, offset):
        self.offset = offset

    def time(self):
        return _REAL_TIME() + self.offset

    def __getattr__(self, name):
        return getattr(time, name)


def _later(offset):
    """Both clocks `offset` seconds ahead: the sender's (mail_contact.now) and the receiver's (notice_view)."""
    from contextlib import ExitStack
    stack = ExitStack()
    stack.enter_context(patch.object(mail_contact, "now", return_value=_future(offset)))
    stack.enter_context(patch.object(hs, "time", _ReceiverClock(offset)))
    return stack


class RefuteRound3PipeTests(AlternativesMixin, PipeRouteBase):
    actor = {"device": "station", "client": "codex", "session": SENDER}

    def admitting_write(self):
        """The fixture pipe write, plus the engine putting the note into the original transcript as a user record
        (what an engine does when it accepts the note, also when the model then does not take it up)."""
        def write(registration, notice):
            self.writes.append((registration, notice))
            route._WRITE_STARTED = False
            route._worker({"registration": registration, "notice": notice})
            stamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
            with self.transcript().open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "user", "sessionId": CHAT, "timestamp": stamp,
                                     "message": {"role": "user", "content": notice}}) + "\n")
            return "written_unverified"
        return write

    def admitted(self, mid, *, queue):
        self.ready(start=False)  # the hook is enrolled but this chat has not restarted: the pipe is the main route
        with patch.object(route, "_write", side_effect=self.admitting_write()):
            sent = self.send_letter(mid, queue=queue)
        self.assertEqual(sent["session_notification"]["native_pipe"]["status"], "admitted")
        self.assertEqual(sent["session_status"], "accepted_placement_unknown")
        return sent

    def assert_window(self, mid, sent):
        # The send result has no receiver report yet: the admission alone is not a wake (and is inside the window).
        out = sent["recipient_wake_outcome"]
        self.assertEqual((out["woken"], out["reason"]), ("unconfirmed", "admitted_placement_unverified"))
        self.assertNotIn("alternatives", sent["follow_up"])
        # msg status with the receiver's ledger: a realtime reminder, true while inside the take-up window.
        fresh = self.status(mid)
        self.assertEqual(fresh["delivery"]["state"], "accepted")
        out = fresh["recipient_wake_outcome"]
        self.assertEqual(self.pick(out, "woken", "reason", "wake_route", "wake_source"),
                         {"woken": True, "reason": "woken_realtime_unread", "wake_route": "native-pipe",
                          "wake_source": "receiver_announcement_ledger"})
        self.assertNotIn("alternatives", fresh["follow_up"])
        # refute2 N1: 300 s and 6 h later, still unread: not true any more, and the feedback names alternatives.
        for seconds in (300, SIX_HOURS):
            with self.subTest(seconds=seconds):
                with _later(seconds):
                    late = self.status(mid)
                out = late["recipient_wake_outcome"]
                self.assertEqual((out["woken"], out["reason"], out["wake_route"]),
                                 ("unconfirmed", "realtime_reminder_unread", "native-pipe"))
                self.assertTrue(out["announced_at"] and out["checked_at"])
                self.assertIn("still not read", late["follow_up"]["confirmed"])
                self.assert_alternatives(late, hook_set_up=True, wait_hook=False, mid=mid)
        self.assertEqual(sent["native_attempt"]["placement"], "unverified")  # the send record says so too

    def pick(self, out, *keys):
        return {k: out.get(k) for k in keys}

    def test_N1_pipe_admission_unread_is_true_only_inside_the_take_up_window(self):
        sent = self.admitted("r06-n1", queue=False)
        self.assert_window("r06-n1", sent)
        # A remote sender sees the same through the v2 report; without a report (an older receiver) the admission
        # alone is unconfirmed, read or not (it was admitted_then_read=true before).
        with _later(SIX_HOURS):
            v2 = mail_lifecycle.apply(self.root, {"op": "status", "id": "r06-n1", "actor": self.actor,
                                                  "operation_id": wake_source.QUERY_V2})
        mail_control.checked_result(dict(v2), "r06-n1")
        sub = {"id": "r06-n1", "client": "claude", "session_status": "accepted_placement_unknown",
               "delivery_receipt": {"scope": "original_session"}, "native_attempt": sent["native_attempt"]}
        remote = cli_contact._compute_wake_outcome("accepted", sub, observation={
            "ok": True, "id": "r06-n1", "scope": "recipient_mailbox", "received_at": v2["received_at"],
            "wake_source": v2["wake_source"]},
            as_of=_future(SIX_HOURS))
        self.assertEqual((remote["woken"], remote["reason"]), ("unconfirmed", "realtime_reminder_unread"))
        older = {"ok": True, "id": "r06-n1", "scope": "recipient_mailbox", "received_at": v2["received_at"]}
        for state, reason in (("accepted", "admitted_placement_unverified"), ("read", "read_wake_source_unverified")):
            obs = {**older, "read_at": v2["received_at"]} if state == "read" else older
            out = cli_contact._compute_wake_outcome(state, sub, observation=obs, as_of=_future(SIX_HOURS))
            self.assertEqual((out["woken"], out["reason"]), ("unconfirmed", reason), state)

    def test_N1_queued_pipe_admission_unread_is_true_only_inside_the_take_up_window(self):
        sent = self.admitted("r06-n1q", queue=True)
        self.assert_window("r06-n1q", sent)
        # A prompt read keeps the realtime wake (must keep).
        self.read("r06-n1q")
        out = self.status("r06-n1q")["recipient_wake_outcome"]
        self.assertEqual((out["woken"], out["reason"], out["wake_route"]), (True, "woken_realtime", "native-pipe"))


class RefuteRound3OfflineTests(AlternativesMixin, Local):
    def zombie_claim(self, mid, *, waiting_since):
        """What a Stop wait hook that outlived its chat does when the letter's signal comes: the same claim, committed
        before printing (claude_wake_waiter._collect_committed), started before the letter arrived."""
        _, norm_home, scope = hook._resolve_hook_profile(self.root, self.slot, self.transcript(), db_timeout=0.5,
                                                         allow_vanished_tail=True)
        reminder, info = claude_wake_waiter._collect_committed(self.root, CHAT, norm_home, scope, self.pulse_key(),
                                                               waiting_before=waiting_since)
        self.assertEqual(original_ids(reminder), [mid])
        self.assertTrue(info.get("ok"))

    def test_N2_a_claim_after_the_chat_closed_is_not_reported_as_a_realtime_wake(self):
        self.enable("--claude-wait-hook", "on")
        self.start(pid=970)
        waiting_since = time.time() - 5  # the zombie's Stop came before the letter
        self.close_chat(970)
        sent = self.send("r06-n2")
        self.assertEqual(sent["native_attempt"]["error_code"], "CLAUDE_HOOK_ENGINE_EXITED")
        self.zombie_claim("r06-n2", waiting_since=waiting_since)
        self.assertEqual(self.causes("r06-n2"), [("wait-hook", "arrival")])  # the ledger alone would say realtime
        for seconds in (0, 60, 300):
            with self.subTest(seconds=seconds):
                with _later(seconds):
                    status = self.status("r06-n2")
                out = status["recipient_wake_outcome"]
                self.assertEqual(self.pick(out, "woken", "reason", "wake_route", "send_cause", "retry"),
                                 {"woken": "unconfirmed", "reason": "reminded_while_chat_offline",
                                  "wake_route": "wait-hook", "send_cause": "engine_exited", "retry": "on_next_start"})
                self.assertTrue(out["announced_at"])
                self.assertIn("not running", status["follow_up"]["confirmed"])
                self.assert_alternatives(status, hook_set_up=True, wait_hook=False, mid="r06-n2")
        # Read soon after (the user reopened and read without a startup reminder): still not a realtime wake.
        self.read("r06-n2")
        out = self.outcome("r06-n2")
        self.assertEqual((out["woken"], out["reason"], out["wake_route"]),
                         ("unconfirmed", "reminded_while_chat_offline", "wait-hook"))
        # The cap leaves startup reminders alone (refute1 I1 still holds; see test_I1_...).
        judged = {"woken": False, "retry": "none", "reason": "reminded_on_next_start"}
        self.assertIs(hs._offline_send(judged, "CLAUDE_HOOK_ENGINE_EXITED", "pending_wake"), judged)

    def test_N2_a_wait_hook_whose_chat_closed_does_not_claim_the_next_letter(self):
        self.enable("--claude-wait-hook", "on")
        self.start(pid=971)
        box, ctx = {}, {}

        def run():
            payload = {"hook_event_name": "Stop", "session_id": CHAT, "transcript_path": str(self.transcript()),
                       "stop_hook_active": False}
            with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.slot)}):
                # production poll: the pulse every 1 s, the periodic engine check only every 5 s
                code, reminder, _ = claude_wake_waiter.run(self.root, self.slot, payload, poll=1.0, max_life=20.0,
                                                           ctx=ctx)
            box.update(code=code, ids=original_ids(reminder))

        worker = threading.Thread(target=run)
        worker.start()
        self.wait_for(lambda: self.lease().get("token"))
        self.close_chat(971)
        sent = self.send("r06-n2w")
        worker.join(30)
        self.assertFalse(worker.is_alive())
        self.assertEqual(box, {"code": 0, "ids": []})
        self.assertEqual(ctx.get("exit"), "engine_gone")
        self.assertEqual(self.ledger(), [])  # nothing was claimed
        self.assertEqual(sent["recipient_wake_outcome"]["reason"], "engine_exited")
        self.assertEqual(self.outcome("r06-n2w")["reason"], "engine_exited")
        # The letter is still owed to the chat's next start, which reminds it (not lost to the closed chat).
        self.start(pid=972, source="resume")
        self.assertEqual(self.start(pid=972, backlog=True, source="resume")[0], 2)
        out = self.outcome("r06-n2w")
        self.assertEqual((out["woken"], out["reason"], out["wake_route"]),
                         (False, "reminded_on_next_start", "startup-backlog"))


class RefuteRound3AdmissionTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        from src.runtime import transport
        self.enterContext(patch.object(transport, "home",
                                       return_value=Path(self.enterContext(tempfile.TemporaryDirectory()))))

    def test_N1_claude_pipe_admission_without_a_receiver_report_is_unconfirmed(self):
        native = {"ok": True, "status": "admitted", "client": "claude", "evidence": "original_trace_user_marker",
                  "model_status": "unverified"}
        sub = submission_for("claude", native, "send_now")
        self.assertEqual(sub["delivery_receipt"]["scope"], "original_session")
        unread = Q.verdict("accepted", sub)
        self.assertEqual((unread["woken"], unread["reason"], unread.get("admitted_at")),
                         ("unconfirmed", "admitted_placement_unverified", Q.QUEUED_AT))
        for state in ("read", "replied"):
            self.assertEqual(Q.verdict(state, sub)["reason"], "read_wake_source_unverified", state)
        self.assertEqual(sub["native_attempt"]["placement"], "unverified")
        # A send recorded before this repair (no placement on a first admission) is judged the same way.
        old = {**sub, "native_attempt": {k: v for k, v in sub["native_attempt"].items() if k != "placement"}}
        self.assertEqual(Q.verdict("accepted", old)["reason"], "admitted_placement_unverified")
        self.assertEqual(Q.verdict("read", old)["reason"], "read_wake_source_unverified")

    def test_the_chats_own_receipt_tool_still_counts(self):
        receipt = dict(CHANNEL_RECEIPT)
        sub = submission_for("claude-channel", receipt, "queue")
        self.assertEqual(sub["delivery_receipt"]["scope"], "original_session")
        self.assertNotIn("placement", sub["native_attempt"])
        out = Q.verdict("accepted", sub)
        self.assertEqual((out["woken"], out["reason"], out["wake_source"]), (True, "admitted", "receiver_admission"))

    def test_I1_portable_original_session_admission_is_unconfirmed_and_current_turn_stays_true(self):
        native = {"ok": True, "status": "admitted", "admission_evidence": "portable_host_ack",
                  "host_placement": "original_session"}
        sub = submission_for("examplehost", native, "queue")
        self.assertEqual(sub["delivery_receipt"]["scope"], "original_session")
        self.assertEqual(Q.verdict("accepted", sub)["reason"], "admitted_placement_unverified")
        self.assertEqual(Q.verdict("read", sub)["reason"], "read_wake_source_unverified")
        self.assertEqual(sub["native_attempt"]["placement"], "unverified")
        again = submission_for("examplehost", {**native, "status": "already_admitted"}, "queue")
        self.assertEqual(Q.verdict("accepted", again)["reason"], "admitted_placement_unverified")
        current = submission_for("examplehost", {**native, "host_placement": "current_turn"}, "send_now")
        self.assertEqual(current["delivery_receipt"]["scope"], "current_turn")
        # Round 5 (refute4 X2): true inside the 120 s take-up window (checked 30 s / read 60 s after the admission);
        # these were checked 4 minutes after it before, which is now unconfirmed.
        self.assertIs(Q.verdict("accepted", current, queried_at=SOON)["woken"], True)
        self.assertEqual(Q.verdict("read", current, read_at=IN_WINDOW, queried_at=IN_WINDOW)["reason"],
                         "admitted_then_read")
        self.assertEqual(Q.verdict("read", current)["reason"], "admitted_read_late")


# ---------------------------------------------------------------- repair round 4 (refute3)

class _Round4Helpers:
    def lose_own_claim(self):
        """The next FileChanged claim loses the mailbox lock (sqlite3.OperationalError), as a busy mailbox does: the
        letter's own signal is spent without a claim (refute3 p03/p04/h09/h20)."""
        real = hook._collect
        state = {"n": 0}

        def once(*a, **k):
            if state["n"] == 0:
                state["n"] += 1
                raise sqlite3.OperationalError("database is locked")
            return real(*a, **k)
        return patch.object(hook, "_collect", side_effect=once)

    def own_signal_lost(self):
        with self.lose_own_claim():
            try:
                self.file_changed()
            except sqlite3.OperationalError:
                pass

    def move_received(self, mid, seconds):
        """The letter physically arrived `seconds` earlier than recorded (done before any claim)."""
        with closing(sqlite3.connect(self.root / "state" / "messages.sqlite3")) as db, db:
            value = db.execute("SELECT received_at FROM messages WHERE id=?", (mid,)).fetchone()[0]
            db.execute("UPDATE messages SET received_at=? WHERE id=?", (_shift(value, seconds), mid))

    def move_supply(self, seconds):
        """The chat's watch supply (its start) happened `seconds` earlier than recorded."""
        path = hs.sidecar(self.root, self.pulse_key(), ".supply.json")
        data = hs._read_json(path)
        data["at"] = float(data["at"]) - seconds
        hs._write_json(path, data)

    def causes(self, mid):
        with closing(sqlite3.connect(self.root / "state" / "messages.sqlite3")) as db:
            return db.execute("SELECT a.route, c.cause FROM claude_hook_announcements a JOIN "
                              "claude_hook_announcement_causes c USING(session, seq, route, instance) "
                              "WHERE a.message_id=? ORDER BY a.at, a.rowid", (mid,)).fetchall()

    def verdict(self, mid):
        out = self.status(mid)["recipient_wake_outcome"]
        return {k: out.get(k) for k in ("woken", "reason", "wake_route", "reminder_cause")}


class RefuteRound4SweptByPipeTests(_Round4Helpers, PipeRouteBase):
    """refute3 B1: letter A's own FileChanged lost the mailbox lock; B came 30 s later and the pipe took B at once; the
    FileChanged that B's signal caused claimed only A. A was reported woken_realtime (true). B's arrival caused that
    claim, so A was swept up (reminded_later), as when B is in the same claim (h09)."""
    actor = {"device": "station", "client": "codex", "session": SENDER}

    def admitting_write(self):
        def write(registration, notice):
            self.writes.append((registration, notice))
            route._WRITE_STARTED = False
            route._worker({"registration": registration, "notice": notice})
            stamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
            with self.transcript().open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "user", "sessionId": CHAT, "timestamp": stamp,
                                     "message": {"role": "user", "content": notice}}) + "\n")
            return "written_unverified"
        return write

    def story(self, prefix, *, learned):
        from src.adapters import claude_engine_versions as versions
        self.ready(start=True)
        self.move_supply(600)
        self.send(prefix + "a")
        self.own_signal_lost()
        self.move_received(prefix + "a", 30)
        patches = [patch.object(route, "_write", side_effect=self.admitting_write())]
        if learned:   # p04: the pipe route is learned (verified for this engine version), so it takes B at once
            patches.append(patch.object(versions, "learned_state", return_value={"learned": "verified",
                                                                                 "basis": "verified_admissions"}))
        else:         # p03: the pipe's hook grace period is over
            patches.append(patch.object(route, "HOOK_GRACE_SECONDS", 0))
        with patches[0], patches[1]:
            sent_b = self.send_letter(prefix + "b", queue=True)
        self.assertEqual(sent_b["session_notification"]["native_pipe"]["status"], "admitted")
        code, _, reminder, _ = self.file_changed()
        self.assertEqual((code, original_ids(reminder)), (2, [prefix + "a"]))  # B's signal claimed only A
        self.assertEqual(self.causes(prefix + "a"), [("file-changed", "swept_up")])
        self.read(prefix + "a")
        self.read(prefix + "b")
        older = self.verdict(prefix + "a")
        self.assertEqual(older, {"woken": False, "reason": "reminded_later", "wake_route": "file-changed",
                                 "reminder_cause": "swept_up"})
        # The same verdict over the v2 report a remote sender gets.
        v2 = mail_lifecycle.apply(self.root, {"op": "status", "id": prefix + "a", "actor": self.actor,
                                              "operation_id": wake_source.QUERY_V2})
        self.assertEqual([i["cause"] for i in v2["wake_source"]["announcements"]], ["swept_up"])
        # An older sender (v1) gets no route for it.
        self.assertNotIn("first_route", wake_source.local_facts(self.root, {"client": "claude", "session": CHAT},
                                                                self.seq(prefix + "a"), version=1,
                                                                read_at=v2.get("read_at"),
                                                                received_at=v2.get("received_at")))
        # B itself, taken by the pipe when it arrived and read at once, stays a realtime wake (must keep).
        newer = self.verdict(prefix + "b")
        self.assertEqual((newer["woken"], newer["reason"], newer["wake_route"]), (True, "woken_realtime", "native-pipe"))

    def test_B1_p04_older_letter_claimed_by_the_signal_of_a_letter_the_learned_pipe_took(self):
        self.story("r06-p04", learned=True)

    def test_B1_p03_older_letter_claimed_by_the_signal_of_a_letter_the_pipe_took_after_its_grace(self):
        self.story("r06-p03", learned=False)


class RefuteRound4SweepTests(_Round4Helpers, AlternativesMixin, Local):
    def test_h09_two_letters_in_one_claim_older_is_swept_up_newer_is_realtime(self):
        self.enable()
        self.start(pid=980)
        self.move_supply(600)
        self.send("r06-h09a")
        self.own_signal_lost()
        self.move_received("r06-h09a", 30)
        self.send("r06-h09b")
        code, _, reminder, _ = self.file_changed()
        self.assertEqual(sorted(original_ids(reminder)), ["r06-h09a", "r06-h09b"])
        self.read("r06-h09a")
        self.read("r06-h09b")
        self.assertEqual(self.verdict("r06-h09a"), {"woken": False, "reason": "reminded_later",
                                                     "wake_route": "file-changed", "reminder_cause": "swept_up"})
        newer = self.verdict("r06-h09b")
        self.assertEqual((newer["woken"], newer["reason"]), (True, "woken_realtime"))

    def resignal(self, mid, seconds, pid):
        self.enable()
        self.start(pid=pid)
        self.move_supply(600)
        self.send(mid)
        self.own_signal_lost()
        self.move_received(mid, seconds)
        hook.deliver_notice_only(self.root, mid, CHAT, claude_home=None, touch_pulse=True)  # as late_reply/_release do
        code, _, reminder, _ = self.file_changed()
        self.assertEqual(original_ids(reminder), [mid])
        self.read(mid)
        return self.verdict(mid)

    def test_h20_its_own_re_signal_60s_after_arrival_is_not_an_arrival(self):
        """R06 fix-all F3: the letter's own arrival claim was lost, so its arrival woke nothing; the reminder came from
        a re-signal (wake recovery, a later pipe give-back, a late reply after its wait) and is reminded_later even
        inside 120 s. A claim of the arrival signal itself stays woken_realtime (h09, test_F3_control_...)."""
        out = self.resignal("r06-h20", 60.0, 981)
        self.assertEqual(out, {"woken": False, "reason": "reminded_later", "wake_route": "file-changed",
                               "reminder_cause": "swept_up"})
        self.assertEqual(self.causes("r06-h20"), [("file-changed", "swept_up")])

    def test_h21_its_own_re_signal_130s_after_arrival_is_swept_up(self):
        out = self.resignal("r06-h21", 130.0, 982)
        self.assertEqual((out["woken"], out["reason"], out["reminder_cause"]), (False, "reminded_later", "swept_up"))

    def test_B1_the_pipe_claiming_an_older_letter_after_a_newer_one_arrived_is_swept_up(self):
        """The same rule on the pipe's own claim (claude_pipe_route._claim): it is recorded as an arrival only while
        no newer letter for the chat had arrived."""
        self.enable()
        self.start(pid=983)
        self.send("r06-pa")
        self.send("r06-pb")  # neither letter's FileChanged came (no claim yet)
        older = route._claim(self.root, CHAT, route_seq(self.root, "r06-pa"), "r06-pa", None)
        newer = route._claim(self.root, CHAT, route_seq(self.root, "r06-pb"), "r06-pb", None)
        self.assertEqual((older["state"], newer["state"]), ("claimed", "claimed"))
        self.assertEqual(self.causes("r06-pa"), [("native-pipe", "swept_up")])
        self.assertEqual(self.causes("r06-pb"), [("native-pipe", "arrival")])

    def test_newest_letter_reads_notice_rows_and_any_routes_announcements(self):
        self.enable()
        self.start(pid=984)
        self.send("r06-n1")
        self.send("r06-n2")
        with closing(sqlite3.connect(self.root / "state" / "messages.sqlite3")) as db:
            self.assertEqual(hs.newest_letter(db, CHAT), route_seq(self.root, "r06-n2"))
            self.assertIsNone(hs.newest_letter(db, "00000000-0000-4000-8000-00000000dead"))
        # n2 is read before any claim; the next claim (of n1) reads the newest letter before it cleans n2's notice
        # row, so n1 is still recorded as swept up, not as reminded by its own arrival.
        self.read("r06-n2")
        code, _, reminder, _ = self.file_changed()
        self.assertEqual(original_ids(reminder), ["r06-n1"])
        self.assertEqual(self.causes("r06-n1"), [("file-changed", "swept_up")])
        # A letter that a route announced stays known through the ledger after its notice row is cleaned.
        self.read("r06-n1")
        self.file_changed()
        with closing(sqlite3.connect(self.root / "state" / "messages.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM claude_file_hook_notices WHERE session=?",
                                        (CHAT,)).fetchone()[0], 0)
            self.assertEqual(hs.newest_letter(db, CHAT), route_seq(self.root, "r06-n1"))
        with closing(sqlite3.connect(":memory:")) as empty:  # no tables at all: unknown, never an error
            self.assertIsNone(hs.newest_letter(empty, CHAT))

    def test_O2_a_session_start_reminder_after_compact_or_clear_is_not_worded_as_a_restart(self):
        for n, source in enumerate(("compact", "clear")):
            with self.subTest(source=source):
                mid = f"r06-o2{source}"
                self.enable()
                self.start(pid=985 + n)
                self.send(mid)  # no FileChanged came (e.g. busy); the chat compacted or cleared its context
                self.assertEqual(self.start(pid=985 + n, backlog=True, source=source)[0], 2)
                status = self.status(mid)
                out = status["recipient_wake_outcome"]
                self.assertEqual((out["woken"], out["reason"], out["wake_route"]),
                                 (False, "reminded_on_next_start", "startup-backlog"))
                self.assertIn("had its context compacted or cleared", status["follow_up"]["confirmed"])
                self.read(mid)

    def test_O1_a_wait_hook_with_no_engine_and_no_parent_to_watch_does_not_claim(self):
        self.enable("--claude-wait-hook", "on")
        self.start(pid=None)  # unattested registration: no engine pid
        box, ctx = {}, {}

        def run():
            payload = {"hook_event_name": "Stop", "session_id": CHAT, "transcript_path": str(self.transcript()),
                       "stop_hook_active": False}
            with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.slot)}), \
                    patch.object(claude_wake_waiter, "_parent", return_value=None):
                code, reminder, _ = claude_wake_waiter.run(self.root, self.slot, payload, poll=0.05, max_life=5.0,
                                                           ctx=ctx)
            box.update(code=code, ids=original_ids(reminder))

        worker = threading.Thread(target=run)
        worker.start()
        self.wait_for(lambda: self.lease().get("token") is not None)  # the waiter has started
        time.sleep(0.3)
        self.send("r06-o1")  # a letter arrives while such a waiter (round 3: still waiting) could claim it
        worker.join(15)
        self.assertFalse(worker.is_alive())
        self.assertEqual((box, ctx.get("exit")), ({"code": 0, "ids": []}, "no_engine_anchor"))
        self.assertEqual(self.ledger(), [])
        # With a parent to watch, the same unattested waiter still claims at arrival (must keep).
        anchor = (os.getpid(), str(official_channel._process(os.getpid())["start"]))
        box2, ctx2 = {}, {}

        def run2():
            payload = {"hook_event_name": "Stop", "session_id": CHAT, "transcript_path": str(self.transcript()),
                       "stop_hook_active": False}
            with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.slot)}), \
                    patch.object(claude_wake_waiter, "_parent", return_value=anchor):
                code, reminder, _ = claude_wake_waiter.run(self.root, self.slot, payload, poll=0.05, max_life=8.0,
                                                           ctx=ctx2)
            box2.update(code=code, ids=original_ids(reminder))

        self.read("r06-o1")
        previous = self.lease().get("token")
        worker = threading.Thread(target=run2)
        worker.start()
        self.wait_for(lambda: self.lease().get("token") not in (None, previous))
        time.sleep(0.3)
        self.send("r06-o1b")
        worker.join(15)
        self.assertEqual(box2, {"code": 2, "ids": ["r06-o1b"]})
        self.assertEqual(self.causes("r06-o1b"), [("wait-hook", "arrival")])

    def test_O7_a_profile_with_the_hook_enabled_is_not_asked_to_enable_it_again(self):
        """The hook is enabled for the chat's own profile, which holds the chat's transcript, but the running chat has
        not restarted since (no hook registration): the feedback says the hook is set up instead of offering to
        enable it. (refute3 k6 ran this without the chat's transcript, so the chat's profile was not knowable and the
        enable command came with "if it is not set up yet".)"""
        self.enable()
        self.transcript()  # the chat's profile holds its transcript (as for any existing chat)
        sent = self.send("r06-o7")
        self.assertNotEqual(sent["recipient_wake_outcome"].get("woken"), True)
        for result in (sent, self.status("r06-o7")):
            self.assertEqual(result["recipient_wake_outcome"]["reason"], "host_contract_changed")
            options = [o["option"] for o in result["follow_up"].get("alternatives") or []]
            self.assertIn("file_hook_set_up", options)
            self.assertNotIn("enable_file_hook", options)
            self.assertIn("file hook is already set up", result["follow_up"]["next"])
            self.assertNotIn("(if it is not set up yet)", result["follow_up"]["next"])


def route_seq(root, mid):
    with closing(sqlite3.connect(Path(root) / "state" / "messages.sqlite3")) as db:
        return db.execute("SELECT seq FROM messages WHERE id=?", (mid,)).fetchone()[0]


class RefuteRound4RuleTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        from src.runtime import transport
        self.enterContext(patch.object(transport, "home",
                                       return_value=Path(self.enterContext(tempfile.TemporaryDirectory()))))

    def test_O4_the_two_second_clock_tolerance_around_a_read(self):
        t0 = "2026-12-14T00:00:00.000+00:00"
        t = lambda s: (datetime.fromisoformat(t0) + timedelta(seconds=s)).isoformat(timespec="milliseconds")
        view = {"announced": True, "observed_at": t(30),
                "announcements": [{"route": "file-changed", "at": t(10), "cause": "arrival"}]}
        inside = hs.classify(view, "read", read_at=t(9), received_at=t(0))  # read 1 s before the recorded reminder
        self.assertEqual((inside["woken"], inside["reason"]), (True, "woken_realtime"))
        outside = hs.classify(view, "read", read_at=t(7), received_at=t(0))  # 3 s before: the reminder came after
        self.assertEqual((outside["woken"], outside["reason"]), (False, "read_without_wake"))
        self.assertEqual(hs.CLOCK_SLACK_SECONDS, 2.0)

    def test_O5_older_original_session_records_without_a_placement_are_unconfirmed(self):
        for status in ("admitted", "already_admitted"):
            with self.subTest(status=status):
                native = {"ok": True, "status": status, "admission_evidence": "portable_host_ack",
                          "host_placement": "original_session"}
                sub = submission_for("examplehost", native, "queue")
                old = {**sub, "native_attempt": {k: v for k, v in sub["native_attempt"].items() if k != "placement"}}
                self.assertEqual(old["native_attempt"]["stage"], "original_session")
                self.assertEqual(Q.verdict("accepted", old)["reason"], "admitted_placement_unverified")
                self.assertEqual(Q.verdict("read", old)["reason"], "read_wake_source_unverified")
                explicit = {**sub, "native_attempt": {**old["native_attempt"], "placement": "original_session"}}
                self.assertEqual(Q.verdict("accepted", explicit)["reason"], "admitted_placement_unverified")
        # The chat's own receipt tool: a new record says so and still counts; an older record of it cannot be told
        # apart from the cases above and is unconfirmed (under-claim).
        receipt = dict(CHANNEL_RECEIPT)
        sub = submission_for("claude-channel", receipt, "queue")
        self.assertEqual(sub["native_attempt"]["read_status"], "explicit_native_tool_receipt")
        self.assertIs(Q.verdict("accepted", sub)["woken"], True)
        old = {**sub, "native_attempt": {k: v for k, v in sub["native_attempt"].items() if k != "read_status"}}
        self.assertEqual(Q.verdict("accepted", old)["reason"], "admitted_placement_unverified")
        # Codex current-turn admission stays true (must keep) inside its 120 s take-up window (round 5, refute4 X2:
        # this was checked 4 minutes after the admission before, which is now admitted_not_taken_up).
        current = submission_for("examplehost", {"ok": True, "status": "admitted",
                                                 "admission_evidence": "portable_host_ack",
                                                 "host_placement": "current_turn"}, "send_now")
        self.assertIs(Q.verdict("accepted", current, queried_at=SOON)["woken"], True)
        self.assertEqual(Q.verdict("accepted", current)["reason"], "admitted_not_taken_up")


# ---------------------------------------------------------------- repair round 5 (refute4)

SWEPT = {"woken": False, "reason": "reminded_later", "wake_route": "file-changed", "reminder_cause": "swept_up"}


class _Round5Views:
    actor = {"device": "station", "client": "codex", "session": SENDER}

    def remote_verdict(self, mid):
        """msg status over a simulated ssh carrier whose far end is the real receiver code on this root."""
        from src.runtime import mail_control_ssh

        def fake_call(root, peer, payload, *, timeout=12, direct=False):
            body = {k: v for k, v in payload.items() if k != "target"}
            answer = mail_lifecycle.apply(root, body, expected_target=payload["target"])
            return json.loads(json.dumps(answer, default=str))
        with patch.object(cli_contact, "carrier_for", return_value="ssh"), \
                patch.object(mail_control_ssh, "call", side_effect=fake_call):
            out = self.status(mid)["recipient_wake_outcome"]
        return {k: out.get(k) for k in ("woken", "reason", "wake_route", "reminder_cause")}

    def assert_swept_everywhere(self, older, newer):
        """The newest letter is swept up in every view: local and ssh msg status, the v2 report a remote R06 sender
        reads, and no route in the v1 report an older sender reads; the older letter is swept up as well."""
        self.assertEqual(self.verdict(newer), SWEPT)
        self.assertEqual(self.remote_verdict(newer), SWEPT)
        self.assertEqual(self.causes(newer)[-1], ("file-changed", "swept_up"))
        self.assertEqual(self.causes(older)[-1], ("file-changed", "swept_up"))
        v2 = mail_lifecycle.apply(self.root, {"op": "status", "id": newer, "actor": self.actor,
                                              "operation_id": wake_source.QUERY_V2})
        self.assertEqual([i["cause"] for i in v2["wake_source"]["announcements"]], ["swept_up"])
        self.assertNotIn("first_route", wake_source.local_facts(self.root, {"client": "claude", "session": CHAT},
                                                                route_seq(self.root, newer), version=1,
                                                                read_at=v2.get("read_at"),
                                                                received_at=v2.get("received_at")))


class RefuteRound5MirrorTests(_Round5Views, _Round4Helpers, Local):
    """refute4 X1 (the mirror of B1): the newest letter B lost its own FileChanged claim; a later signal written for an
    older letter A (its re-signal by deliver_notice_only, as wake recovery and the pipe's _release write it, or
    late_reply's own Claude wake) caused the FileChanged that claimed A and B together, and B was recorded as an
    arrival (woken_realtime). The receiver now records which letter's signal was written last for the chat
    (claude_hook_signals, in the same transaction as the notice row, before the pulse): a claim that another letter's
    signal caused is swept_up. R06 fix-all F3: B's own re-signal (m03, the h20 class) is not its arrival either; only
    a letter's own arrival signal (claude_hook_signals.kind='arrival') can make a claim an arrival."""

    def two_lost(self, prefix, pid, *, a_age, b_age):
        older, newer = prefix + "a", prefix + "b"
        self.enable()
        self.start(pid=pid)
        self.move_supply(3600)
        self.send(older)
        self.own_signal_lost()
        self.move_received(older, a_age)
        self.send(newer)
        self.own_signal_lost()
        self.move_received(newer, b_age)
        return older, newer

    def claim_both(self, older, newer):
        code, _, reminder, _ = self.file_changed()
        self.assertEqual((code, sorted(original_ids(reminder))), (2, [older, newer]))

    def test_X1_m01_a_re_signal_for_the_older_letter_sweeps_up_the_newest(self):
        older, newer = self.two_lost("r06-m01", 990, a_age=200.0, b_age=20.0)
        self.assertTrue(hook.deliver_notice_only(self.root, older, CHAT, claude_home=None, touch_pulse=True)["ok"])
        self.claim_both(older, newer)
        self.assertEqual(self.verdict(newer), SWEPT)  # unread
        self.read(newer)
        self.assert_swept_everywhere(older, newer)

    def test_X1_m02_late_replys_wake_for_the_older_letter_sweeps_up_the_newest(self):
        from src.runtime import late_reply
        older, newer = self.two_lost("r06-m02", 991, a_age=90.0, b_age=10.0)
        late_reply._wake_claude(self.root, {"id": older, "read_at": None}, {"session": CHAT})
        self.claim_both(older, newer)
        self.read(newer)
        self.assert_swept_everywhere(older, newer)

    def test_X1_m06_the_newest_read_70s_after_such_a_claim_is_still_swept_up(self):
        older, newer = self.two_lost("r06-m06", 992, a_age=300.0, b_age=40.0)
        hook.deliver_notice_only(self.root, older, CHAT, claude_home=None, touch_pulse=True)
        self.claim_both(older, newer)
        self.read(newer)
        with closing(sqlite3.connect(self.root / "state" / "messages.sqlite3")) as db, db:
            value = db.execute("SELECT read_at FROM messages WHERE id=?", (newer,)).fetchone()[0]
            db.execute("UPDATE messages SET read_at=? WHERE id=?", (_shift(value, -70), newer))
        self.assertEqual(self.verdict(newer), SWEPT)

    def test_X1_m03_the_newest_letters_own_re_signal_is_not_an_arrival(self):
        """R06 fix-all F3 (the h20 class): B's own arrival claim was lost; its later re-signal is not its arrival, so
        B is swept up in every view as well. The arrival-signal control is h09 / test_F3_control_..."""
        older, newer = self.two_lost("r06-m03", 993, a_age=200.0, b_age=20.0)
        hook.deliver_notice_only(self.root, newer, CHAT, claude_home=None, touch_pulse=True)
        self.claim_both(older, newer)
        self.read(newer)
        self.assert_swept_everywhere(older, newer)
        self.assertEqual(self.causes(newer), [("file-changed", "swept_up")])

    def test_the_last_signal_is_recorded_with_the_notice_and_unknown_means_the_round_4_rule(self):
        self.enable()
        self.start(pid=994)
        self.send("r06-s1")
        self.send("r06-s2")
        with closing(sqlite3.connect(self.root / "state" / "messages.sqlite3")) as db:
            self.assertEqual(hs.last_signal(db, CHAT), route_seq(self.root, "r06-s2"))
            self.assertIsNone(hs.last_signal(db, "00000000-0000-4000-8000-00000000dead"))
        with closing(sqlite3.connect(":memory:")) as empty:  # no table (an older writer): unknown, never an error
            self.assertIsNone(hs.last_signal(empty, CHAT))
        # Unknown last signal: the newest letter of the claim decides, as in round 4 (h09 stays as it is).
        now = time.time()
        rule = dict(route="file-changed", now=now, arrived=now - 5, watch_since=(now - 60, "SessionStart"))
        self.assertEqual(hs.announcement_cause(**rule, newest=True), "arrival")
        self.assertEqual(hs.announcement_cause(**rule, newest=False), "swept_up")


class RefuteRound5MirrorPipeTests(_Round5Views, _Round4Helpers, PipeRouteBase):
    def test_X1_m05_the_pipe_giving_an_older_letter_back_sweeps_up_the_newest(self):
        """The real pipe code: the pipe claims older A (_claim); B arrives and its own FileChanged loses the lock; the
        pipe gives A back after a certain non-delivery (_release: un-announce and re-signal A). The FileChanged this
        re-signal causes claims A and B; B is read at once and is swept up, not woken in real time."""
        self.ready(start=True)
        self.move_supply(3600)
        self.send_letter("r06-m05a", queue=True)
        self.own_signal_lost()
        self.move_received("r06-m05a", 60.0)
        claim = route._claim(self.root, CHAT, self.seq("r06-m05a"), "r06-m05a", "inst-r06-m05")
        self.assertEqual(claim["state"], "claimed")
        self.send_letter("r06-m05b", queue=True)
        self.own_signal_lost()
        self.move_received("r06-m05b", 15.0)
        self.assertTrue(route._release(self.root, CHAT, claim, "inst-r06-m05", identifier="r06-m05a"))
        code, _, reminder, _ = self.file_changed()
        self.assertEqual((code, sorted(original_ids(reminder))), (2, ["r06-m05a", "r06-m05b"]))
        self.read("r06-m05b")
        self.assert_swept_everywhere("r06-m05a", "r06-m05b")


def _after(seconds, base=None):
    return (datetime.fromisoformat(base or Q.QUEUED_AT) + timedelta(seconds=seconds)).isoformat(timespec="milliseconds")


CURRENT_TURN_ADMISSIONS = {
    "codex_send_now": ("codex", "send_now", {"ok": True, "status": "admitted", "delivery_mode": "send_now",
                                            "admission_evidence": "native_send_now_accepted",
                                            "model_status": "unverified", "read_status": "unverified"}),
    "opencode_steer": ("opencode", "send_now", {"ok": True, "status": "admitted", "delivery": "steer",
                                               "delivery_mode": "steer",
                                               "admission_evidence": "native_session_prompt_accepted",
                                               "model_status": "unverified"}),
    "dsh_steer": ("dsh", "send_now", {"ok": True, "status": "admitted", "delivery_mode": "steer",
                                     "admission": {"accepted": True, "api": "sessionController.prompt",
                                                   "observed_running": True}}),
    "portable_current_turn": ("examplehost", "send_now", {"ok": True, "status": "admitted",
                                                         "admission_evidence": "portable_host_ack",
                                                         "host_placement": "current_turn"}),
}
# The chat's own receipt tool answered this send's own channel event within the send's wait: the three receiver-clock
# times of that event (Codex 10:37) come with it; claude-channel is queue-only, so the mode is always queue.
RECEIPT_TOOL = ("claude-channel", "queue", {"ok": True, "status": "already_admitted",
                                            "admission_evidence": "official_channel_receipt_tool",
                                            "read_status": "explicit_native_tool_receipt",
                                            "channel_received_at": RECEIVED_AT,
                                            "channel_dispatched_at": _after(-0.8),
                                            "channel_receipt_at": _after(-0.3)})


def admission_view(sub, state, *, now, read_at=None, received_at=None, read_scope="session", reply_at=None,
                   action="status", wrap=False):
    """One letter's verdict through the real sender path (_guide_letter -> _compute_wake_outcome -> refine_outcome ->
    honest). action 'status' carries the recipient-mailbox observation and the query time (as local, ssh and direct
    msg status do; wrap=True gives the observation in the {"evidence": ...} shape of a remote answer); 'send' is the
    send's own result (no observation, no query time: the check's time is now, as for msg send and msg send
    --wait-reply)."""
    record = {}
    if read_at:
        record["read_at"] = read_at
    if reply_at:
        record["reply"] = {"id": "qw1-answer", "received_at": reply_at, "source": "local_addressed_inbox"}
    target = {"device": "station", "client": sub["client"], "session": "synthetic-chat"}
    if action == "send":
        result = {**sub, "delivery": {"state": state, "record": record}, "recipient_identity": target,
                  "communication_intent": "request_reply"}
    else:
        obs = {"ok": True, "id": "qw1-letter", "scope": "recipient_mailbox"}
        obs.update({k: v for k, v in (("read_at", read_at), ("received_at", received_at)) if v})
        if read_at:
            obs["read_scope"] = read_scope
        result = {"id": "qw1-letter", "delivery": {"state": state, "record": record},
                  "recipient_observation": {"ok": True, "status": "observed", "evidence": obs} if wrap else obs,
                  "queried_at": now,
                  "dispatch": {"submission": sub, "recipient": target, "intent": "request_reply"}}
    with patch.object(mail_contact, "now", return_value=now):
        cli_contact._guide_letter(result, SimpleNamespace(action=action, transport="local"))
    return result


class RefuteRound5TakeUpTests(unittest.TestCase):
    """refute4 X2: a current-turn admission (Codex send_now, OpenCode steer, dsh steer, a portable host's current_turn
    ack) was woken=true however late it was read, or while still unread hours later. It now counts only inside the
    take-up window Claude's routes use (TAKE_UP_SECONDS = NOT_CONSUMING_SECONDS, 120 s): still unread after it is
    admitted_not_taken_up, read or answered only later admitted_read_late, both 'unconfirmed' with the times. Each
    bound is taken on one clock only (the read against the letter's arrival on the receiver's clock; the reply and,
    for a letter still unread, this check against the send's own start on the sender's clock). R06 fix-all (Codex
    10:37): a record without the send's start, a device-scope read or a read without its arrival time never counts;
    on a local route the two sides share one clock, so their times must be consistent. The chat's own receipt tool
    answering this send's own channel event (with its three times) is its own take-up."""

    def setUp(self):
        import tempfile
        from src.runtime import transport
        self.enterContext(patch.object(transport, "home",
                                       return_value=Path(self.enterContext(tempfile.TemporaryDirectory()))))

    def sub(self, client, native, mode, **kw):
        """A send record as the real send path stores it (R06 fix-all: with the send's own start)."""
        return submission_for(client, native, mode, started_at=STARTED_AT, **kw)

    def matrix(self, sub):
        out = lambda r: r["recipient_wake_outcome"]
        got = dict(received_at=RECEIVED_AT)  # a status observation carries the mailbox arrival with the read
        return {
            "unread_+30s": out(admission_view(sub, "accepted", now=_after(30))),
            "unread_+6h": out(admission_view(sub, "accepted", now=_after(SIX_HOURS))),
            "read_+60s": out(admission_view(sub, "read", read_at=_after(60), now=_after(61), **got)),
            "read_+4min": out(admission_view(sub, "read", read_at=_after(240), now=_after(241), **got)),
            "read_+6h": out(admission_view(sub, "read", read_at=_after(SIX_HOURS), now=_after(SIX_HOURS + 1), **got)),
            "replied_+6h": out(admission_view(sub, "replied", read_at=_after(SIX_HOURS),
                                              reply_at=_after(SIX_HOURS + 30), now=_after(SIX_HOURS + 31), **got)),
        }

    def test_X2_a01_matrix_for_every_current_turn_adapter(self):
        self.assertEqual(hs.TAKE_UP_SECONDS, hs.NOT_CONSUMING_SECONDS)
        self.assertEqual(hs.TAKE_UP_SECONDS, 120)
        for name, (client, mode, native) in CURRENT_TURN_ADMISSIONS.items():
            with self.subTest(adapter=name):
                sub = self.sub(client, native, mode)
                self.assertEqual(sub["delivery_receipt"]["scope"], "current_turn")
                m = self.matrix(sub)
                self.assertEqual((m["unread_+30s"]["woken"], m["unread_+30s"]["reason"]), (True, "admitted"))
                self.assertEqual(m["unread_+6h"], {"woken": "unconfirmed", "retry": "none",
                                                   "reason": "admitted_not_taken_up", "admitted_at": Q.QUEUED_AT,
                                                   "checked_at": _after(SIX_HOURS)})
                self.assertEqual((m["read_+60s"]["woken"], m["read_+60s"]["reason"]), (True, "admitted_then_read"))
                for case in ("read_+4min", "read_+6h", "replied_+6h"):
                    self.assertEqual((m[case]["woken"], m[case]["reason"], m[case]["admitted_at"]),
                                     ("unconfirmed", "admitted_read_late", Q.QUEUED_AT), case)
                self.assertEqual(m["read_+4min"]["read_at"], _after(240))
                self.assertEqual(m["replied_+6h"]["reply_received_at"], _after(SIX_HOURS + 30))
                for case in ("unread_+6h", "read_+4min", "read_+6h", "replied_+6h"):
                    self.assertNotIn("wake_source", m[case], case)
                # An older record without the send's start (written before this repair) never counts (under-claim).
                old = self.matrix(submission_for(client, native, mode, started_at=None))
                self.assertEqual({k: v["woken"] for k, v in old.items()}, dict.fromkeys(old, "unconfirmed"))

    def test_X2_the_chats_own_receipt_tool_is_its_own_take_up(self):
        client, mode, native = RECEIPT_TOOL
        m = self.matrix(self.sub(client, native, mode))
        self.assertEqual({k: (v["woken"], v["reason"]) for k, v in m.items()},
                         {"unread_+30s": (True, "admitted"), "unread_+6h": (True, "admitted"),
                          "read_+60s": (True, "admitted_then_read"), "read_+4min": (True, "admitted_then_read"),
                          "read_+6h": (True, "admitted_then_read"), "replied_+6h": (True, "admitted_then_read")})
        self.assertEqual(m["read_+6h"]["announced_at"], _after(-0.8))  # the event's own dispatch time
        # Without the event's three times or the send's start (an older record, or a replay) it is unconfirmed.
        bare = {k: v for k, v in native.items() if not k.startswith("channel_")}
        for sub in (self.sub(client, bare, mode), submission_for(client, native, mode, started_at=None)):
            self.assertEqual({v["woken"] for v in self.matrix(sub).values()}, {"unconfirmed"})

    def test_X2_one_clock_per_bound(self):
        client, mode, native = CURRENT_TURN_ADMISSIONS["codex_send_now"]
        # Two clocks only exist across devices: a remote (ssh/direct) send.
        sub = self.sub(client, native, mode, transport="ssh")
        late_query = _after(SIX_HOURS)
        # The receiver's clock is an hour ahead: read 50 s after the letter reached its mailbox is in time, although
        # its read time is an hour after the sender's admission time (the two clocks are never compared).
        ahead = admission_view(sub, "read", received_at=_after(3600 - 1), read_at=_after(3600 + 50), now=late_query)
        self.assertEqual(ahead["recipient_wake_outcome"]["reason"], "admitted_then_read")
        # The receiver's clock is an hour behind: read 300 s after arrival is late, although its read time is before
        # the admission time on the sender's clock.
        behind = admission_view(sub, "read", received_at=_after(-3600), read_at=_after(-3600 + 300), now=late_query)
        self.assertEqual(behind["recipient_wake_outcome"]["reason"], "admitted_read_late")
        # The arrival time a send recorded (inbox_received_at) serves the same way when the observation has none.
        with_inbox = {**sub, "native_attempt": {**sub["native_attempt"], "inbox_received_at": _after(3600 - 1)}}
        self.assertEqual(admission_view(with_inbox, "read", read_at=_after(3600 + 50), now=late_query)
                         ["recipient_wake_outcome"]["reason"], "admitted_then_read")
        # A reply that came 60 s after the admission (this device's clock) shows a take-up in time, checked hours later.
        quick = admission_view(sub, "replied", reply_at=_after(60), now=late_query)
        self.assertEqual(quick["recipient_wake_outcome"]["reason"], "admitted_then_read")
        slow = admission_view(sub, "replied", reply_at=_after(500), now=late_query)
        self.assertEqual((slow["recipient_wake_outcome"]["reason"], slow["recipient_wake_outcome"]["reply_received_at"]),
                         ("admitted_read_late", _after(500)))
        # A device-scope read (not the chat's) is not the chat's take-up time: with no session read or reply, the
        # take-up time is unreported (Codex O2; before, this check's time stood in for it).
        device = admission_view(sub, "read", received_at=_after(0), read_at=_after(10), read_scope="device",
                                now=late_query)
        self.assertEqual((device["recipient_wake_outcome"]["woken"], device["recipient_wake_outcome"]["reason"]),
                         ("unconfirmed", "admitted_take_up_unreported"))
        # On a local route both sides share one clock: an arrival outside the send's own start..ACK is inconsistent
        # and never counts (fail closed).
        local = self.sub(client, native, mode)
        skewed = admission_view(local, "read", received_at=_after(3600 - 1), read_at=_after(3600 + 50), now=late_query)
        self.assertEqual(skewed["recipient_wake_outcome"]["woken"], "unconfirmed")

    def test_X2_every_view_send_wait_status_and_remote(self):
        for name, (client, mode, native) in CURRENT_TURN_ADMISSIONS.items():
            with self.subTest(adapter=name):
                sub = self.sub(client, native, mode)
                # msg send: judged when the send returns, inside the window.
                sent = admission_view(sub, "accepted", action="send", now=_after(1))
                self.assertEqual(sent["recipient_wake_outcome"]["reason"], "admitted")
                # msg send --wait-reply: the reply (its arrival on this device) came within the window / only after it.
                waited = admission_view(sub, "replied", action="send", reply_at=_after(85), now=_after(90))
                self.assertEqual(waited["recipient_wake_outcome"]["reason"], "admitted_then_read")
                waited_long = admission_view(sub, "replied", action="send", reply_at=_after(495), now=_after(500))
                self.assertEqual(waited_long["recipient_wake_outcome"]["reason"], "admitted_read_late")
                # msg status, local and remote (ssh or direct answer: the observation inside "evidence").
                for wrap in (False, True):
                    status = admission_view(sub, "accepted", now=_after(SIX_HOURS), wrap=wrap)
                    self.assertEqual(status["recipient_wake_outcome"]["reason"], "admitted_not_taken_up")
                    follow = status["follow_up"]
                    self.assertIn("admitted_not_taken_up", follow["confirmed"])
                    self.assertIn(Q.QUEUED_AT, follow["confirmed"])
                    self.assertIn("ask its user to resume it", follow["next"])
                    read = admission_view(sub, "read", received_at=RECEIVED_AT, read_at=_after(30),
                                          now=_after(SIX_HOURS), wrap=wrap)
                    self.assertEqual(read["recipient_wake_outcome"]["reason"], "admitted_then_read")

    def test_X2_the_window_is_the_shared_named_constant(self):
        client, mode, native = CURRENT_TURN_ADMISSIONS["codex_send_now"]
        sub = self.sub(client, native, mode)
        with patch.object(hs, "TAKE_UP_SECONDS", 30):
            self.assertEqual(admission_view(sub, "read", received_at=RECEIVED_AT, read_at=_after(60), now=_after(61))
                             ["recipient_wake_outcome"]["reason"], "admitted_read_late")
            self.assertEqual(admission_view(sub, "accepted", now=_after(45))
                             ["recipient_wake_outcome"]["reason"], "admitted_not_taken_up")

if __name__ == "__main__":
    unittest.main()
