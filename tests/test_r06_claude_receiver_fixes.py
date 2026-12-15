"""R06 fix-all (Claude receiver): F2, F3, F5, O2 (wait hook anchor), the wait hook's engine-check/claim window,
claude_hook_signals pruning, AG-02 (v1_report as_of, fail closed) and Codex O1/O2 (receiver part).

Principle: woken=true only when this letter's own arrival caused a realtime reminder taken up within 120 s, with route
and time; under-claiming is fine, over-claiming is not. A genuine realtime arrival stays true; a startup reminder stays
reminded_on_next_start.
"""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

try:
    import test_r06_status_honesty as R
    from test_claude_wake_routes import CHAT, original_ids
except ImportError:  # pragma: no cover - loaded as tests.<name>
    from tests import test_r06_status_honesty as R
    from tests.test_claude_wake_routes import CHAT, original_ids
from src.adapters import claude_file_hook as hook, claude_hook_state as hs, claude_wake_waiter, official_channel
from src.runtime import late_reply

T0 = "2026-12-15T00:00:00.000+00:00"


def t(seconds):
    return (datetime.fromisoformat(T0) + timedelta(seconds=seconds)).isoformat(timespec="milliseconds")


def signal_rows(root):
    with closing(sqlite3.connect(Path(root) / "state" / "messages.sqlite3")) as db:
        return db.execute("SELECT session, seq, kind FROM claude_hook_signals").fetchall()


class ReceiverFlowTests(R._Round4Helpers, R.Local):
    def verdict(self, mid):
        out = self.status(mid)["recipient_wake_outcome"]
        return {k: out.get(k) for k in ("woken", "reason", "wake_route", "reminder_cause")}

    # ---------------------------------------------------------------- F2
    def test_F2_compact_touch_before_its_supply_is_written_is_a_startup_reminder(self):
        self.enable()
        self.start(pid=1201)
        self.move_supply(3600)
        self.send("r06-f2")
        self.own_signal_lost()
        self.move_received("r06-f2", 20.0)
        # /compact: SessionStart touches the pulse; its watch supply is not written yet when FileChanged claims.
        with patch.object(hs, "record_supply", return_value=False):
            self.start(pid=1201, source="compact")
        self.assertIsNotNone(hs.read_touch(self.root, self.pulse_key()))
        code, _, reminder, _ = self.file_changed()
        self.assertEqual((code, original_ids(reminder)), (2, ["r06-f2"]))
        self.assertEqual(self.causes("r06-f2"), [("file-changed", "startup")])
        self.read("r06-f2")
        self.assertEqual(self.verdict("r06-f2"), {"woken": False, "reason": "reminded_on_next_start",
                                                  "wake_route": "file-changed", "reminder_cause": None})

    def test_F2_control_a_letter_arriving_after_the_touch_stays_a_realtime_wake(self):
        self.enable()
        self.start(pid=1202)
        with patch.object(hs, "record_supply", return_value=False):
            self.start(pid=1202, source="compact")
        self.send("r06-f2c")
        self.assertEqual(self.file_changed()[0], 2)
        self.read("r06-f2c")
        out = self.status("r06-f2c")["recipient_wake_outcome"]
        self.assertEqual((out["woken"], out["reason"], out["wake_route"]), (True, "woken_realtime", "file-changed"))
        self.assertTrue(out["announced_at"])
        self.assertEqual(self.causes("r06-f2c"), [("file-changed", "arrival")])

    # ---------------------------------------------------------------- F3
    def test_F3_the_letters_own_re_signal_within_120s_is_not_an_arrival(self):
        for mid, pid, writer in (("r06-f3a", 1203, "notice_only"), ("r06-f3b", 1204, "late_reply")):
            with self.subTest(writer=writer):
                self.enable()
                self.start(pid=pid)
                self.move_supply(600)
                self.send(mid)
                self.own_signal_lost()
                self.move_received(mid, 60.0)
                if writer == "notice_only":  # wake recovery / a later pipe give-back
                    hook.deliver_notice_only(self.root, mid, CHAT, claude_home=None, touch_pulse=True)
                else:  # a late reply's wake after its wait ended
                    late_reply._wake_claude(self.root, {"id": mid, "read_at": None}, {"session": CHAT})
                self.assertIn((CHAT, R.route_seq(self.root, mid), "resignal"), signal_rows(self.root))
                code, _, reminder, _ = self.file_changed()
                self.assertEqual((code, original_ids(reminder)), (2, [mid]))
                self.read(mid)
                self.assertEqual(self.verdict(mid), {"woken": False, "reason": "reminded_later",
                                                     "wake_route": "file-changed", "reminder_cause": "swept_up"})
                self.assertEqual(self.causes(mid), [("file-changed", "swept_up")])

    def test_F3_control_the_arrival_signal_stays_a_realtime_wake(self):
        self.enable()
        self.start(pid=1205)
        self.send("r06-f3c")
        self.assertIn((CHAT, R.route_seq(self.root, "r06-f3c"), "arrival"), signal_rows(self.root))
        self.assertEqual(self.file_changed()[0], 2)
        self.read("r06-f3c")
        self.assertEqual(self.verdict("r06-f3c")["reason"], "woken_realtime")

    # ---------------------------------------------------------------- F5
    def test_F5_no_signal_row_or_no_kind_under_claims(self):
        for mid, pid, damage in (("r06-f5a", 1206, "no_row"), ("r06-f5b", 1207, "old_table")):
            with self.subTest(damage=damage):
                self.enable()
                self.start(pid=pid)
                self.send(mid)
                seq = R.route_seq(self.root, mid)
                with closing(sqlite3.connect(self.root / "state" / "messages.sqlite3")) as db, db:
                    db.execute("DROP TABLE claude_hook_signals")
                    if damage == "old_table":  # a row written before kinds were recorded
                        db.execute("CREATE TABLE claude_hook_signals (session TEXT NOT NULL PRIMARY KEY, "
                                   "seq INTEGER NOT NULL, at REAL NOT NULL)")
                        db.execute("INSERT INTO claude_hook_signals VALUES (?,?,?)", (CHAT, seq, time.time()))
                self.assertEqual(self.file_changed()[0], 2)
                self.read(mid)
                out = self.verdict(mid)
                self.assertIsNot(out["woken"], True)
                self.assertEqual((out["reason"], out["reminder_cause"]), ("reminded_later", "swept_up"))

    # ---------------------------------------------------------------- O2 and the engine-check/claim window
    def run_waiter(self, box, ctx, *, parent=None, max_life=8.0):
        payload = {"hook_event_name": "Stop", "session_id": CHAT, "transcript_path": str(self.transcript()),
                   "stop_hook_active": False}
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.slot)}), \
                patch.object(claude_wake_waiter, "_parent", return_value=parent):
            code, reminder, _ = claude_wake_waiter.run(self.root, self.slot, payload, poll=0.05, max_life=max_life,
                                                       ctx=ctx)
        box.update(code=code, ids=original_ids(reminder))

    def test_O2_an_unattested_waiter_anchors_on_its_own_engine_not_on_a_shell(self):
        self.enable("--claude-wait-hook", "on")
        self.start(pid=None)  # unattested registration
        self.engine(1208)     # the engine this hook runs under (its claude.exe ancestor)
        box, ctx = {}, {}
        worker = threading.Thread(target=self.run_waiter, args=(box, ctx))
        worker.start()
        self.wait_for(lambda: self.lease().get("token") is not None)
        time.sleep(0.3)
        self.close_chat(1208)  # the chat's engine goes away; a shell parent would still be alive
        worker.join(15)
        self.assertFalse(worker.is_alive())
        self.assertEqual((box, ctx.get("exit")), ({"code": 0, "ids": []}, "engine_gone"))
        self.send("r06-o2")
        self.assertEqual(self.ledger(), [])

    def test_O2_parent_lookup_skips_shell_and_interpreter_wrappers(self):
        me = os.getpid()
        chain = {me: 101, 101: 102, 102: 103}
        images = {101: "C:\\Windows\\System32\\cmd.exe", 102: "C:\\venv\\Scripts\\python.exe",
                  103: "C:\\x\\claude.exe"}
        proc = lambda pid: {"start": f"s{pid}", "image": images[pid], "same_user": True} if pid in images else None
        with patch.object(official_channel, "_parents", return_value=chain), \
                patch.object(official_channel, "_process", side_effect=proc):
            self.assertEqual(claude_wake_waiter._parent(), (103, "s103"))
        images[103] = "C:\\Program Files\\Git\\bin\\bash.exe"
        with patch.object(official_channel, "_parents", return_value=chain), \
                patch.object(official_channel, "_process", side_effect=proc):
            self.assertIsNone(claude_wake_waiter._parent())  # only wrappers: no anchor (the waiter then stops)

    def test_engine_gone_between_check_and_claim_gives_the_claim_back(self):
        self.enable("--claude-wait-hook", "on")
        self.start(pid=1209)
        real = claude_wake_waiter._collect_committed

        def claim_then_engine_exits(*a, **k):
            out = real(*a, **k)
            if out[0]:
                self.close_chat(1209)
            return out
        box, ctx = {}, {}
        with patch.object(claude_wake_waiter, "_collect_committed", side_effect=claim_then_engine_exits):
            worker = threading.Thread(target=self.run_waiter, args=(box, ctx))
            worker.start()
            self.wait_for(lambda: self.lease().get("token") is not None)
            self.send("r06-gb")
            worker.join(15)
        self.assertFalse(worker.is_alive())
        self.assertEqual((box, ctx.get("exit")), ({"code": 0, "ids": []}, "engine_gone"))
        self.assertEqual([r for r in self.ledger() if r[1] == "wait-hook"], [])
        self.assertEqual(self.causes("r06-gb"), [])
        # The letter stays for the chat's next start, which reminds it (never a realtime wake).
        self.start(pid=1210)
        self.start(pid=1210, backlog=True, source="startup")
        self.read("r06-gb")
        self.assertEqual(self.verdict("r06-gb")["reason"], "reminded_on_next_start")


class SignalTableTests(unittest.TestCase):
    def test_signal_rows_are_pruned_and_old_tables_gain_a_kind(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE messages (seq INTEGER PRIMARY KEY)")
            db.executemany("INSERT INTO messages VALUES (?)", [(1,), (2,), (3,)])
            db.execute("CREATE TABLE claude_hook_signals (session TEXT NOT NULL PRIMARY KEY, seq INTEGER NOT NULL, "
                       "at REAL NOT NULL)")
            now = time.time()
            db.execute("INSERT INTO claude_hook_signals VALUES ('old', 1, ?)", (now - hs.LEDGER_KEEP_SECONDS - 5,))
            db.execute("INSERT INTO claude_hook_signals VALUES ('gone', 99, ?)", (now,))
            db.execute("INSERT INTO claude_hook_signals VALUES ('keep', 2, ?)", (now,))
            self.assertEqual(hs.last_signal_info(db, "keep")["kind"], None)
            self.assertEqual(hs.arrival_signal_seq(db, "keep"), 0)  # no kind recorded: under-claim
            hs.note_signal(db, "new", 3)
            rows = sorted(db.execute("SELECT session, seq, kind FROM claude_hook_signals").fetchall())
            self.assertEqual(rows, [("keep", 2, None), ("new", 3, "arrival")])
            hs.note_signal(db, "new", 3, kind="resignal")
            self.assertEqual(hs.arrival_signal_seq(db, "new"), 0)
            self.assertEqual(hs.last_signal(db, "new"), 3)
            hs.note_signal(db, "new", 3, kind="arrival")
            self.assertEqual(hs.arrival_signal_seq(db, "new"), 3)
        with closing(sqlite3.connect(":memory:")) as empty:
            self.assertIsNone(hs.last_signal_info(empty, "x"))
            self.assertEqual(hs.arrival_signal_seq(empty, "x"), 0)


class LateReplyKindTests(unittest.TestCase):
    def test_only_a_wake_on_the_replys_own_arrival_is_an_arrival_signal(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        seen = []

        def fake(root_, identifier, session, **kw):
            seen.append(kw.get("signal_kind"))
            return {"ok": True, "pulsed": True}
        with patch.object(hook, "deliver_notice_only", side_effect=fake):
            for n, arrival in enumerate((True, False)):
                with closing(late_reply._db(root, create=True)) as db, db:
                    now = time.time()
                    db.execute("INSERT INTO late_replies VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                               (f"req-{n}", "local", json.dumps({"client": "claude", "session": CHAT}), None,
                                now, now - 1, "ended", None, None, None, now))
                    row = db.execute("SELECT * FROM late_replies WHERE request_id=?", (f"req-{n}",)).fetchone()
                out = late_reply._deliver_once(root, row, {"id": f"reply-{n}"}, arrival=arrival)
                self.assertEqual(out["state"], "delivered")
        self.assertEqual(seen, ["arrival", "resignal"])


class ReportRuleTests(unittest.TestCase):
    """Codex O1/O2 and AG-02, receiver part: contradictions or missing facts never yield woken=true."""

    view = {"announced": True, "signal_recorded": True, "first_route": "file-changed", "first_announced_at": t(5),
            "announcements": [{"route": "file-changed", "at": t(5), "cause": "arrival"}], "observed_at": t(30)}

    def test_complete_reports_keep_realtime_true_with_route_and_time(self):
        out = hs.classify(self.view, "pending_wake", received_at=t(0))
        self.assertEqual((out["woken"], out["reason"], out["wake_route"], out["announced_at"]),
                         (True, "woken_realtime_unread", "file-changed", t(5)))
        out = hs.classify(self.view, "read", read_at=t(20), received_at=t(0))
        self.assertEqual((out["woken"], out["reason"]), (True, "woken_realtime"))
        start = {**self.view, "first_route": "startup-backlog",
                 "announcements": [{"route": "startup-backlog", "at": t(5), "cause": "startup"}]}
        self.assertEqual(hs.classify(start, "read", read_at=t(20), received_at=t(0))["reason"],
                         "reminded_on_next_start")

    def test_contradictions_and_missing_facts_are_never_true(self):
        cases = {
            "observed_before_reminder": ({**self.view, "observed_at": t(1)}, "pending_wake", None, t(0)),
            "observation_time_missing": ({k: v for k, v in self.view.items() if k != "observed_at"}, "pending_wake",
                                         None, t(0)),
            "announced_false": ({**self.view, "announced": False}, "read", t(20), t(0)),
            "arrival_time_missing": (self.view, "read", t(20), None),
        }
        for issue, (view, state, read_at, received) in cases.items():
            with self.subTest(issue=issue):
                out = hs.classify(view, state, read_at=read_at, received_at=received, as_of=t(10))
                self.assertEqual((out["woken"], out["reason"], out["report_issue"]),
                                 ("unconfirmed", "wake_report_inconsistent", issue))
                self.assertTrue(hs.sender_guidance(out))
                # an older sender's v1 report names no route for it either
                self.assertNotIn("first_route", hs.v1_report(view, read_at=read_at, received_at=received) or {})

    def test_v1_report_judges_as_of_the_receivers_observation(self):
        aged = {**self.view, "observed_at": t(600)}
        self.assertNotIn("first_route", hs.v1_report(aged, received_at=t(0)))
        fresh = hs.v1_report(self.view, received_at=t(0))
        self.assertEqual((fresh["first_route"], fresh["first_announced_at"]), ("file-changed", t(5)))

    def test_a_device_level_read_is_not_the_chats_take_up(self):
        sub = {"native_attempt": {"error_code": "CLAUDE_HOOK_SIGNAL_WRITTEN", "observed_at": t(0)}}
        base = {"woken": True, "retry": "none", "reason": "already_read"}
        obs = {"ok": True, "scope": "recipient_mailbox", "hook_notice": self.view, "read_at": t(20),
               "received_at": t(0)}
        session = hs.refine_outcome(base, "read", sub, observation={**obs, "read_scope": "session"})
        self.assertEqual((session["woken"], session["reason"]), (True, "woken_realtime"))
        for scope in ("device", None):
            with self.subTest(read_scope=scope):
                out = hs.refine_outcome(base, "read", sub, observation={**obs, "read_scope": scope})
                self.assertIsNot(out["woken"], True)
                self.assertEqual(out["reason"], "realtime_take_up_unreported")
        # v1 report for an older sender: a device-level read is not a take-up either (when the caller passes the scope)
        aged = {**self.view, "observed_at": t(600)}
        self.assertEqual(hs.v1_report(aged, read_at=t(20), received_at=t(0), read_scope="session")["first_route"],
                         "file-changed")
        self.assertNotIn("first_route", hs.v1_report(aged, read_at=t(20), received_at=t(0), read_scope="device"))

    def test_refine_fails_closed(self):
        sub = {"native_attempt": {"error_code": "CLAUDE_HOOK_SIGNAL_WRITTEN"}}
        with patch.object(hs, "classify", side_effect=TypeError("broken report")):
            out = hs.refine_outcome({"woken": True, "reason": "already_read"}, "read", sub,
                                    observation={"ok": True, "scope": "recipient_mailbox", "hook_notice": self.view})
            self.assertEqual((out["woken"], out["reason"]), ("unconfirmed", "read_wake_source_unverified"))
            out = hs.refine_outcome({"woken": True, "reason": "admitted"}, "accepted", sub,
                                    observation={"ok": True, "scope": "recipient_mailbox", "hook_notice": self.view})
            self.assertEqual((out["woken"], out["reason"]), ("unconfirmed", "wake_verdict_unverified"))
            keep = {"woken": "unconfirmed", "reason": "hook_signal_written"}
            self.assertEqual(hs.refine_outcome(keep, "pending_wake", sub, observation={
                "ok": True, "scope": "recipient_mailbox", "hook_notice": self.view}), keep)


if __name__ == "__main__":
    unittest.main()
