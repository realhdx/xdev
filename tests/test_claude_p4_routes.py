"""P4: a default send to the exact Claude chat takes the hook reminder; late replies wake the waiting chat once; the
watch supply is recorded after it was printed; one diagnostic row per hook call and xdev diag; honest sender wake
status; C: numeric and named (org-*) account slots.

Synthetic profiles, registrations and keys in temporary folders only; no real engine, key or settings file.
"""
from contextlib import closing
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import threading
import time
import unittest
from unittest.mock import patch

from src.adapters import (claude, claude_file_hook as hook, claude_hook_diag as diag, claude_hook_state as hs,
                          claude_pipe_route as route, claude_reception, claude_send_modes as modes, claude_slots)
from src.cli import contact as cli_contact
from src.runtime import late_reply, mail_control, mail_lifecycle, messages, wake_source

try:
    from test_claude_wake_routes import CHAT, CHAT_B, EXEC_2331, LEGACY_MISS, SENDER, WakeRouteBase, original_ids
    from test_claude_pipe_route import PipeRouteBase
except ImportError:  # pragma: no cover - loaded as tests.<name>
    from tests.test_claude_wake_routes import CHAT, CHAT_B, EXEC_2331, LEGACY_MISS, SENDER, WakeRouteBase, original_ids
    from tests.test_claude_pipe_route import PipeRouteBase

ORIGINAL_CANDIDATES = claude._candidate_homes


class P4Base(WakeRouteBase):
    def notices(self, mid):
        with closing(sqlite3.connect(self.root / "state" / "messages.sqlite3")) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='claude_file_hook_notices'").fetchone():
                return 0  # the table is created by the first hook notice; none was written
            return db.execute("SELECT COUNT(*) FROM claude_file_hook_notices WHERE message_id=?", (mid,)).fetchone()[0]

    def item(self, mid):
        return messages.handle(self.root, "wait", {"id": mid, "timeout": 0})["message"]

    def ask(self, mid, *, wait="0"):
        argv = ["msg", "send", "--to", "station", "--client", "claude", "--session", CHAT_B, "--id", mid,
                "--text", "question " + mid, "--from-client", "claude", "--from-session", CHAT, "--wait-reply", wait]
        with patch.object(claude, "_submit_legacy", return_value=dict(LEGACY_MISS)):
            return self.cli(argv)

    def answer(self, original, mid):
        return self.cli(["msg", "send", "--reply-to", original, "--id", mid, "--text", "answer " + mid,
                         "--from-client", "claude", "--from-session", CHAT_B])


# ---------------------------------------------------------------- (1) default send, mapped modes, route named

class DefaultSendTests(P4Base):
    def test_default_send_to_the_exact_chat_takes_the_hook_route_and_preflight_names_it(self):
        self.enable()
        self.start(pid=730, execpath=EXEC_2331)
        plan = self.cli(["msg", "preflight", "--to", "station", "--client", "claude", "--session", CHAT])
        plan = plan["preflight"]["route_plan"]
        self.assertEqual(plan["send_now"]["expected_route"], "file_hook")
        self.assertEqual((plan["steer"]["sent_as"], plan["steer"]["fallback"]), ("queue", True))
        self.assertEqual(plan["idle_only"]["route"], "hook_reminder")
        sent = self.send("p4-now", queue=False)
        notice = sent["session_notification"]
        self.assertEqual(notice["error_code"], "CLAUDE_HOOK_SIGNAL_WRITTEN")
        self.assertEqual(notice["route_taken"], {"route": "file_hook"})
        self.assertNotIn("delivery", self.item("p4-now")["recipient_endpoint"])  # a plain default send on the wire
        code, _, text, _ = self.file_changed()
        self.assertEqual((code, original_ids(text)), (2, ["p4-now"]))

    def test_a_mismatched_session_or_profile_is_refused(self):
        self.slot.mkdir(parents=True, exist_ok=True)
        other = self.tmp / "profile_other" / "config"
        other.mkdir(parents=True)
        endpoint = {"device": "station", "client": "claude", "session": CHAT}
        item = {"recipient_endpoint_source": "envelope", "to": "station", "recipient_endpoint": dict(endpoint),
                "recipient_identity": dict(endpoint)}
        self.assertTrue(hook.file_hook_eligible(item, CHAT, root=self.root))
        queued = {**item, "recipient_endpoint": {**endpoint, "delivery": "queue"}}
        self.assertTrue(hook.file_hook_eligible(queued, CHAT, root=self.root))
        self.assertFalse(hook.file_hook_eligible(item, CHAT_B, root=self.root))
        self.assertFalse(hook.file_hook_eligible(item, CHAT, str(other), root=self.root))
        self.assertFalse(hook.file_hook_eligible({**item, "recipient_endpoint_source": "explicit_local_annotation"},
                                                 CHAT, root=self.root))
        pinned_ep = {**endpoint, "claude_home": str(self.slot)}
        pinned = {**item, "recipient_endpoint": pinned_ep, "recipient_identity": pinned_ep}
        self.assertTrue(hook.file_hook_eligible(pinned, CHAT, str(self.slot), root=self.root))
        self.assertFalse(hook.file_hook_eligible(pinned, CHAT, str(other), root=self.root))

    def test_idle_only_and_steer_take_the_hook_reminder_and_say_so(self):
        self.enable()
        self.start(pid=731)
        for flag, mid in (("--idle-only", "p4-idle"), ("--steer", "p4-steer")):
            argv = ["msg", "send", "--to", "station", "--client", "claude", "--session", CHAT, "--id", mid,
                    "--text", "x", flag, "--as-device", "--one-way"]
            with patch.object(claude, "_submit_legacy", return_value=dict(LEGACY_MISS)):
                out = self.cli(argv)
            mapping = out["delivery_mapping"]
            self.assertEqual((mapping["requested"], mapping["sent_as"], mapping["route"], mapping["fallback"]),
                             (flag[2:].replace("-", "_"), "queue", "hook_reminder", flag == "--steer"))
            self.assertIn("note_zh", mapping)
            self.assertEqual(self.item(mid)["recipient_endpoint"]["delivery"], "queue")  # what 1.1.4 accepts
            self.assertEqual(out["session_notification"]["error_code"], "CLAUDE_HOOK_SIGNAL_WRITTEN")
        with patch.object(claude, "_submit_legacy", return_value=dict(LEGACY_MISS)):
            again = self.cli(["ai", "--client", "claude", "--session", CHAT, "--steer", "p4-idle"])
        self.assertEqual(again["delivery_mapping"]["requested"], "steer")
        self.assertEqual(modes.map_flags("opencode", True, False, False), (True, False, False, None))

    def test_the_hook_writes_no_second_signal_after_the_pipe_reminded(self):
        self.enable()
        self.start(pid=732)
        before = self.pulse().read_bytes()
        with patch.object(route, "pipe_reminded", return_value=True):
            sent = self.send("p4-pr", queue=False, sender=False)
        notice = sent["session_notification"]
        self.assertEqual(notice["hook_status"], "reminded_by_pipe_route")
        self.assertEqual(notice["route_taken"]["route"], "native_pipe")
        self.assertEqual(self.pulse().read_bytes(), before)
        self.assertEqual(self.notices("p4-pr"), 0)
        self.assertEqual(self.file_changed()[0], 0)


class SendModeUnitTests(unittest.TestCase):
    def test_route_taken_and_plan(self):
        hook_result = {"backend": "documented_file_changed_hook", "error_code": "CLAUDE_HOOK_SIGNAL_WRITTEN"}
        self.assertEqual(modes.route_taken(hook_result), {"route": "file_hook"})
        self.assertEqual(modes.route_taken({**hook_result, "native_pipe": {"status": "written_unverified",
                                                                           "mode": "parallel"}}),
                         {"route": "file_hook", "beside": ["native_pipe"]})
        self.assertEqual(modes.route_taken({**hook_result, "native_pipe": {"status": "deferred_to_hook"}}),
                         {"route": "file_hook"})
        self.assertEqual(modes.route_taken({"ok": True, "status": "admitted", "evidence": "original_trace_user_marker"}),
                         {"route": "legacy_pipe"})
        self.assertEqual(modes.route_taken({"ok": False, "status": "requires_activation",
                                            "diagnostic_code": "no_live_registration"}),
                         {"route": "inbox_only", "reason": "no_live_registration"})
        plan = modes.plan([{"route": "legacy_pipe", "usable_now": False},
                           {"route": "file_hook", "usable_now": True, "learned": "candidate"},
                           {"route": "native_pipe", "usable_now": True}])
        self.assertEqual(plan["send_now"], {"expected_route": "file_hook", "beside": ["native_pipe"]})
        self.assertEqual(plan["queue"], plan["send_now"])
        self.assertEqual(modes.plan([])["send_now"]["expected_route"], "inbox_only")


# ---------------------------------------------------------------- (2) late replies

class LateReplyTests(P4Base):
    def test_a_reply_after_the_wait_wakes_the_waiting_chat_once_through_its_hook(self):
        self.enable()
        self.start(pid=740)
        asked = self.ask("p4-ask")
        fallback = asked["reply_wait"]["late_reply_fallback"]
        self.assertEqual(fallback["state"], "ended")
        self.assertEqual(fallback["endpoint"], {"client": "claude", "session": CHAT, "delivery": "queue"})
        self.assertEqual(set(self.item("p4-ask")["reply_endpoint"]), {"device", "channel", "request_id"})  # wire unchanged
        before = self.pulse().read_bytes()
        reply = self.answer("p4-ask", "p4-ans")
        wake = reply["late_reply_wake"]
        self.assertEqual((wake["state"], wake["outcome"], wake["route"]), ("delivered", "hook_signal_written", "file_hook"))
        self.assertNotEqual(self.pulse().read_bytes(), before)
        code, _, text, _ = self.file_changed()
        self.assertEqual((code, original_ids(text)), (2, ["p4-ans"]))
        again = self.answer("p4-ask", "p4-ans2")  # at most once per exchange
        self.assertNotIn("late_reply_wake", again)
        self.assertEqual(late_reply.status(self.root, "p4-ask")["state"], "delivered")
        sources = [p["source"] for n in diag.view(self.root, CHAT)["notices"] if n["message_id"] == "p4-ans"
                   for p in n["pulse_writes"]]
        self.assertEqual(sources, ["late_reply"])

    def test_a_reply_during_a_resumed_wait_is_returned_not_woken_and_a_missed_one_wakes_when_the_wait_ends(self):
        self.enable()
        self.start(pid=741)
        self.ask("p4-r1")
        self.assertTrue(late_reply.resume(self.root, "p4-r1", 300))
        reply = self.answer("p4-r1", "p4-r1a")
        self.assertNotIn("late_reply_wake", reply)
        self.assertEqual(late_reply.status(self.root, "p4-r1")["state"], "waiting")
        ended = late_reply.wait_ended(self.root, "p4-r1", got_reply=False)  # the wait ended without returning it
        self.assertEqual((ended["state"], ended["outcome"]), ("delivered", "hook_signal_written"))
        self.assertIsNone(late_reply.on_arrival(self.root, self.item("p4-r1a")))
        # A wait that got its reply leaves nothing to wake.
        self.ask("p4-r2")
        late_reply.resume(self.root, "p4-r2", 300)
        self.assertEqual(late_reply.wait_ended(self.root, "p4-r2", got_reply=True)["state"], "answered")
        self.assertNotIn("late_reply_wake", self.answer("p4-r2", "p4-r2a"))

    def test_concurrent_arrivals_deliver_at_most_once_and_a_device_sender_has_no_fallback(self):
        calls = []

        def fake(root, message, fallback):
            calls.append(message["id"])
            time.sleep(0.05)
            return "hook_signal_written", {"route": "file_hook"}

        chat = {"device": "station", "client": "claude", "session": CHAT}
        with patch.dict(late_reply.DISPATCH, {"claude": fake}):
            late_reply.register(self.root, "p4-cc", chat, peer="station", wait_seconds=0)
            with closing(late_reply._db(self.root)) as db, db:
                db.execute("UPDATE late_replies SET state='ended' WHERE request_id='p4-cc'")
                row = db.execute("SELECT * FROM late_replies WHERE request_id='p4-cc'").fetchone()
            threads = [threading.Thread(target=late_reply._deliver_once, args=(self.root, row, {"id": f"r{i}"}))
                       for i in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
        self.assertEqual(len(calls), 1)
        self.assertIsNone(late_reply.register(self.root, "p4-dev", None, peer="station", wait_seconds=0))
        self.assertIsNone(late_reply.register(self.root, "p4-oc", {**chat, "client": "opencode"}, peer="station",
                                              wait_seconds=0))


# ---------------------------------------------------------------- (3) supply after print, (4) diagnostics

class SupplyAndDiagnosticsTests(P4Base):
    def run_cli_hook(self, payload):
        events = []

        class Out(io.StringIO):
            def write(inner, text):
                if text.strip():
                    events.append("print")
                return super().write(text)

        real_note = hs.note_invocation

        def spy(*args, **kwargs):
            events.append("note")
            return real_note(*args, **kwargs)

        out = Out()
        stdin = io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode("utf-8")), encoding="utf-8")
        with patch.object(sys, "stdin", stdin), patch.object(sys, "stdout", out), \
                patch.object(hs, "note_invocation", side_effect=spy), \
                patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.slot)}):
            rc = hook.cli_main([hook.HOOK_MARKER, "--root", str(self.root), "--profile", str(self.slot)])
        return rc, out.getvalue(), events

    def test_watch_paths_are_printed_before_the_supply_with_session_is_recorded(self):
        self.enable()
        self.engine(750)
        start = {"hook_event_name": "SessionStart", "session_id": CHAT, "transcript_path": str(self.transcript()),
                 "source": "startup", "cwd": str(self.tmp)}
        rc, printed, events = self.run_cli_hook(start)
        self.assertEqual(rc, 0)
        self.assertIn("watchPaths", printed)
        self.assertEqual(events[:2], ["print", "note"])
        supply = hs.read_supply(self.root, self.pulse_key())
        self.assertEqual((supply["session"], supply["cwd"], supply["event"]), (CHAT, hs.cwd_key(str(self.tmp)), "SessionStart"))
        moved = str(self.tmp / "elsewhere")
        rc, printed, events = self.run_cli_hook({"hook_event_name": "CwdChanged", "session_id": CHAT,
                                                 "transcript_path": str(self.transcript()), "old_cwd": str(self.tmp),
                                                 "new_cwd": moved, "cwd": moved})
        self.assertEqual((rc, events[:2]), (0, ["print", "note"]))
        supply = hs.read_supply(self.root, self.pulse_key())
        self.assertEqual((supply["session"], supply["cwd"], supply["event"]), (CHAT, hs.cwd_key(moved), "CwdChanged"))
        self.assertIn("cwd_resupplied_at", supply)
        calls = diag.view(self.root, CHAT)["hook_calls"]
        self.assertEqual([(c["event"], c["mode"], c["watch"]) for c in calls],
                         [("SessionStart", "sync", True), ("CwdChanged", "sync", True)])
        self.assertEqual(calls[-1]["cwd"], hs.cwd_key(moved))

    def test_a_busy_diagnostic_store_never_blocks_or_fails_a_hook(self):
        diag.note_pulse(self.root, CHAT, "seed", "send")
        lock = sqlite3.connect(self.root / "state" / diag.DB_NAME, timeout=0)
        try:
            lock.execute("BEGIN EXCLUSIVE")
            t0 = time.monotonic()
            self.assertFalse(diag.record_call(self.root, {"hook_event_name": "FileChanged", "session_id": CHAT}, {}, 0,
                                              mode="async", reminded=False))
            self.assertFalse(diag.note_pulse(self.root, CHAT, "m", "send"))
            self.assertLess(time.monotonic() - t0, 2.0)
        finally:
            lock.rollback()
            lock.close()

    def test_each_hook_call_leaves_one_row_and_diag_joins_signal_writes_and_announcements(self):
        self.enable()
        self.start(pid=760)
        self.send("p4-d1")
        self.assertEqual(self.file_changed()[0], 2)
        self.assertEqual(self.file_changed()[0], 0)
        view = self.cli(["diag", "claude", "--session", CHAT, "--since", "1h"])
        calls = view["hook_calls"]
        self.assertEqual([(c["event"], c["outcome"]) for c in calls],
                         [("SessionStart", "nothing_to_remind"), ("FileChanged", "claimed_and_woke"),
                          ("FileChanged", "nothing_to_remind")])
        self.assertTrue(calls[0]["watch"])
        self.assertEqual((calls[1]["mode"], calls[1]["rc"], calls[1]["claimed"], len(calls[1]["pk"])), ("async", 2, 1, 16))
        notice = {n["message_id"]: n for n in view["notices"]}["p4-d1"]
        self.assertEqual([p["source"] for p in notice["pulse_writes"]], ["send"])
        self.assertEqual([a["route"] for a in notice["announcements"]], ["file-changed"])
        self.assertTrue(notice["announcements"][0]["at"] >= notice["pulse_writes"][0]["at"])
        self.assertEqual(view["listener_state"], "watch_expected")
        self.assertNotIn("Body p4-d1", json.dumps(view))  # no letter text
        self.assertEqual(self.cli(["diag", "claude", "--session", CHAT, "--since", "2999-01-01T00:00:00+00:00"])
                         ["hook_calls"], [])

    def test_claim_lost_and_error_outcomes(self):
        self.enable()
        self.start(pid=761)
        self.send("p4-d2")
        with closing(sqlite3.connect(self.root / "state" / "messages.sqlite3")) as db, db:
            db.execute("UPDATE claude_file_hook_notices SET announcing_token='other-route', announcing_at=? "
                       "WHERE message_id='p4-d2'", (time.time(),))
        self.assertEqual(self.file_changed()[0], 0)
        with patch.object(hook, "_dispatch_hook", side_effect=ValueError("boom")):
            with self.assertRaises(ValueError):
                self.file_changed()
        calls = diag.view(self.root, CHAT)["hook_calls"]
        self.assertEqual([c["outcome"] for c in calls[-2:]], ["claim_lost_to_other_route", "error"])
        self.assertEqual((calls[-2]["lost"], calls[-1]["error"]), (1, "ValueError"))


# ---------------------------------------------------------------- (5) honest sender status

class HonestStatusTests(P4Base):
    def test_the_receiver_reports_its_wake_source_only_to_a_sender_that_asks(self):
        self.enable()
        self.start(pid=770)
        self.send("p4-w1")
        self.assertEqual(self.file_changed()[0], 2)
        self.read("p4-w1")
        actor = {"device": "station", "client": "codex", "session": SENDER}
        old = mail_lifecycle.apply(self.root, {"op": "status", "id": "p4-w1", "actor": actor,
                                               "operation_id": mail_lifecycle.HOST_PLACEMENT_QUERY})
        self.assertNotIn("wake_source", old)
        mail_control.checked_result(dict(old), "p4-w1")
        # R06: an older (v1) sender still gets only the v1 keys; this receiver fills them from its own verdict (here a
        # realtime wake taken up in time), so the old sender's route-only rule cannot over-claim.
        v1 = mail_lifecycle.apply(self.root, {"op": "status", "id": "p4-w1", "actor": actor,
                                              "operation_id": wake_source.QUERY})
        self.assertEqual(v1["wake_source"]["first_route"], "file-changed")
        self.assertTrue(v1["wake_source"]["first_announced_at"])
        self.assertLessEqual(set(v1["wake_source"]), set(wake_source.KEYS))
        mail_control.checked_result(dict(v1), "p4-w1")
        new = mail_lifecycle.apply(self.root, {"op": "status", "id": "p4-w1", "actor": actor,
                                               "operation_id": wake_source.QUERY_V2})
        self.assertEqual(new["wake_source"]["first_route"], "file-changed")
        self.assertEqual([(a["route"], a["cause"]) for a in new["wake_source"]["announcements"]],
                         [("file-changed", "arrival")])
        mail_control.checked_result(dict(new), "p4-w1")
        with self.assertRaises(ValueError):
            mail_control.checked_result({**new, "wake_source": {"first_route": "telepathy"}}, "p4-w1")
        sub = {"id": "p4-w1", "native_attempt": {"error_code": "CLAUDE_HOOK_SIGNAL_WRITTEN"}}
        older_peer = cli_contact._compute_wake_outcome("read", sub, observation=dict(old))
        self.assertEqual((older_peer["woken"], older_peer["reason"]), ("unconfirmed", "read_wake_source_unverified"))
        merged = wake_source.merge(dict(old), new)
        woke = cli_contact._compute_wake_outcome("read", sub, observation=merged)
        self.assertEqual((woke["woken"], woke["reason"], woke["wake_route"], woke["announced_at"]),
                         (True, "woken_realtime", "file-changed", new["wake_source"]["first_announced_at"]))
        # A v1 report (no causes) is not read as a realtime wake by an R06 sender.
        v1_only = cli_contact._compute_wake_outcome("read", sub, observation=wake_source.merge(dict(old), v1))
        self.assertEqual((v1_only["woken"], v1_only["reason"]), ("unconfirmed", "wake_cause_unrecorded"))

    def test_honest_rules(self):
        read = {"woken": True, "retry": "none", "reason": "already_read"}
        self.assertEqual(wake_source.honest(read, "read", {"session_status": "already_read"})["reason"],
                         "read_without_wake")
        self.assertEqual(wake_source.honest(read, "read", {})["woken"], "unconfirmed")
        # A status check alone cannot prove take-up. Attribute a real session read to this letter.
        accepted_attempt = {"id": "p4-admission", "native_attempt": {
            "outcome": "accepted", "stage": "current_turn", "transport": "local",
            "started_at": "2026-12-13T00:00:00+00:00", "observed_at": "2026-12-13T00:00:01+00:00"}}
        def checked_at(when):
            observation = {"ok": True, "id": "p4-admission", "scope": "recipient_mailbox",
                           "read_scope": "session", "received_at": "2026-12-13T00:00:00+00:00", "read_at": when}
            return wake_source.honest(read, "read", accepted_attempt, observation=observation, as_of=when)
        admitted = checked_at("2026-12-13T00:01:00+00:00")
        self.assertEqual((admitted["woken"], admitted["reason"], admitted["wake_source"]),
                         (True, "admitted_then_read", "receiver_admission"))
        late = checked_at("2026-12-13T06:00:00+00:00")
        self.assertEqual((late["woken"], late["reason"]), ("unconfirmed", "admitted_read_late"))
        # R06 (F4): an admission whose placement the adapter could not verify is not a wake, read or not.
        unverified = {"native_attempt": {"outcome": "accepted", "observed_at": "2026-12-13T00:00:00+00:00",
                                         "placement": "unverified"}}
        self.assertEqual(wake_source.honest(read, "read", unverified)["reason"], "read_wake_source_unverified")
        self.assertEqual(wake_source.honest({"woken": True, "retry": "none", "reason": "admitted"}, "accepted",
                                            unverified)["reason"], "admitted_placement_unverified")
        # R06 (F5): "admitted" without the accepted attempt and its time is not a wake.
        self.assertEqual(wake_source.honest({"woken": True, "retry": "none", "reason": "admitted"}, "accepted", {}),
                         {"woken": "unconfirmed", "retry": "none", "reason": "admission_time_unreported"})
        no_time = wake_source.honest({"woken": True, "retry": "none", "reason": "woken_realtime",
                                      "wake_route": "file-changed"}, "read", {},
                                     observation={"ok": True, "scope": "recipient_mailbox",
                                                  "hook_notice": {"first_route": "file-changed"}})
        self.assertEqual((no_time["woken"], no_time["reason"]), ("unconfirmed", "realtime_time_unreported"))
        pending = {"woken": "unconfirmed", "retry": "on_next_start", "reason": "x"}
        lost = {"native_attempt": {"listener_state": "watch_lost_after_cd"}}
        self.assertEqual(wake_source.listener_passthrough(pending, "pending_wake", lost)["listener_state"],
                         "watch_lost_after_cd")
        self.assertNotIn("listener_state", wake_source.listener_passthrough(pending, "read", lost))


# ---------------------------------------------------------------- C: numeric and named account slots

class SlotRootTests(PipeRouteBase):
    def setUp(self):
        super().setUp()
        self.profile = self.tmp / "userprofile"
        self.accounts = self.profile / ".rec" / "claude" / "accounts"
        for name in ("10001", "org-demo"):
            (self.accounts / name / "config").mkdir(parents=True)
        (self.accounts / "org-empty").mkdir()  # no config folder: not a home
        (self.accounts / "notes.txt").write_text("not a slot", encoding="utf-8")
        self.enterContext(patch.object(Path, "home", return_value=self.profile))
        self.enterContext(patch.dict(os.environ, {"USERPROFILE": str(self.profile),
                                                  "LOCALAPPDATA": str(self.tmp / "local")}))
        self.enterContext(patch.object(claude, "_candidate_homes", side_effect=ORIGINAL_CANDIDATES))

    @staticmethod
    def norm(path):
        return os.path.normcase(str(Path(path).resolve()))

    def test_numeric_and_named_slots_are_homes_and_a_live_registration_under_an_org_slot_is_found(self):
        homes, incomplete = claude_slots.slot_homes()
        self.assertEqual(([h.parent.name for h in homes], incomplete), (["10001", "org-demo"], False))
        org = self.accounts / "org-demo" / "config"
        self.register_pipe(home=org)
        listed, incomplete = route.homes(self.root, CHAT)
        self.assertIn(self.norm(org), {self.norm(h) for h in listed})
        self.assertFalse(incomplete)
        found = route.scan(self.root, CHAT, None)
        self.assertEqual(len(found["live"]), 1)
        self.assertEqual(self.norm(found["live"][0]["registration"]["home"]), self.norm(org))
        # The pinned legacy route scans the org slot too; this 2.1.331 registration is only counted, never used.
        self.assertEqual(claude._select_home(None, CHAT)[3], 1)
        discovered = {self.norm(item["home"]) for item in claude_reception.discover(self.root)}
        self.assertTrue({self.norm(org), self.norm(self.accounts / "10001" / "config")} <= discovered)
        self.assertNotIn(self.norm(self.accounts / "org-empty" / "config"), discovered)

    def test_more_slots_than_the_bound_are_reported_as_incomplete_discovery(self):
        for index in range(claude_slots.MAX_SLOTS + 1):
            (self.accounts / f"org-{index:03d}" / "config").mkdir(parents=True)
        homes, incomplete = claude_slots.slot_homes()
        self.assertTrue(incomplete)
        self.assertLessEqual(len(homes), claude_slots.MAX_SLOTS)
        self.assertTrue(claude._candidate_homes()[1])
        self.assertTrue(route.homes(self.root, CHAT)[1])
        self.assertEqual(claude._select_home(None, CHAT)[2], "discovery_incomplete")
        self.assertTrue(claude_reception.discover_bounded(self.root)[1])


# ---------------------------------------------------------------- review.11 (Codex's review of review.10)

CODEX_CHAT = "10000000-0000-4000-8000-000000000001"


class Review11LateReplyAndStatusTests(P4Base):
    """B1 honest Codex late-reply states, I3 recovery of a wait that ended without wait_ended, I1 reuse of the
    receiver's announcement, I2 check_same_id wording, N1 machine receipts out of both inbox views."""

    def codex_exchange(self, key, *, wait_seconds=0, end=True):
        sender = {"device": "station", "client": "codex", "session": CODEX_CHAT}
        peer = {"device": "station", "client": "claude", "session": CHAT_B}
        messages.handle(self.root, "deliver", {
            "id": key, "from": "station", "to": "station", "kind": "message", "text": "question",
            "sender_endpoint": sender, "recipient_identity": peer,
            "reply_endpoint": {"device": "station", "channel": "tool_result", "request_id": key}})
        late_reply.register(self.root, key, sender, peer="station", wait_seconds=wait_seconds, expected_sender=peer)
        if end:
            late_reply.wait_ended(self.root, key, got_reply=False)
        return {"id": key + "-answer", "from": "station", "to": "station", "kind": "reply", "text": "answer",
                "reply_to": key, "sender_endpoint": peer, "recipient_identity": sender}

    def overdue(self, key):
        with closing(late_reply._db(self.root)) as db, db:
            db.execute("UPDATE late_replies SET wait_until = wait_until - 1000 WHERE request_id=?", (key,))

    def test_B1_a_missing_codex_queue_is_recorded_as_not_submitted_with_its_reason(self):
        home = self.tmp / "codex_home"
        home.mkdir()
        with patch.dict(os.environ, {"XDEV_CODEX_HOME": str(home), "XDEV_CODEX_CLI": str(self.tmp / "missing.exe")}):
            answer = self.codex_exchange("b1-missing")
            wake = messages.handle(self.root, "deliver", answer)["late_reply_wake"]
        self.assertEqual((wake["state"], wake["outcome"], wake["reason"]),
                         ("not_submitted", "not_submitted", "CODEX_QUEUE_CLI_UNAVAILABLE"))
        ledger = late_reply.status(self.root, "b1-missing")
        self.assertEqual((ledger["state"], ledger["outcome"], ledger["reason"]),
                         ("not_submitted", "not_submitted", "CODEX_QUEUE_CLI_UNAVAILABLE"))

    def test_B1_only_a_confirmed_queue_is_queued_and_an_unknown_result_is_never_submitted_again(self):
        from src.adapters import sessions
        cases = [({"ok": True, "status": "queued", "queue_id": "q"}, ("delivered", "queued_to_codex")),
                 ({"ok": True, "status": "already_queued"}, ("delivered", "queued_to_codex")),
                 ({"ok": False, "status": "requires_activation", "requires_activation": True,
                   "error_code": "CODEX_NATIVE_RECEIVER_REQUIRES_REGISTRATION"}, ("not_submitted", "not_submitted")),
                 ({"ok": False, "status": "unknown", "outcome": "unknown", "error_code": "CODEX_TIMEOUT"},
                  ("unknown", "submission_unknown"))]
        for number, (result, expected) in enumerate(cases):
            key = f"b1-case-{number}"
            answer = self.codex_exchange(key)
            with patch.object(sessions, "submit", return_value=dict(result)) as calls:
                wake = messages.handle(self.root, "deliver", answer)["late_reply_wake"]
                messages.handle(self.root, "deliver", answer)  # the same envelope again
                self.assertEqual(calls.call_count, 1, key)
            self.assertEqual((wake["state"], wake["outcome"]), expected, key)
            self.assertEqual(late_reply.status(self.root, key)["state"], expected[0], key)
            if expected[0] == "unknown":
                self.assertEqual(wake["next"], "check_same_id")

    def test_I3_a_wait_that_exited_without_wait_ended_is_woken_once_by_the_recovery_entry(self):
        from src.adapters import sessions
        answer = self.codex_exchange("i3-exit", wait_seconds=1, end=False)
        queued = {"ok": True, "status": "queued", "queue_id": "q"}
        with patch.object(sessions, "submit", return_value=dict(queued)) as calls:
            arrived = messages.handle(self.root, "deliver", answer)
            self.assertNotIn("late_reply_wake", arrived)  # the waiting call was to return it
            self.assertEqual(late_reply.status(self.root, "i3-exit")["state"], "waiting")
            self.overdue("i3-exit")
            self.assertEqual(late_reply.status(self.root, "i3-exit")["state"], "ended")  # past deadline + grace
            self.cli(["msg", "inbox", "--as-client", "claude", "--as-session", CHAT_B])  # any local msg command
            self.cli(["msg", "inbox", "--as-client", "claude", "--as-session", CHAT_B])
            messages.handle(self.root, "deliver", answer)
            self.assertEqual(calls.call_count, 1)
        self.assertEqual(late_reply.status(self.root, "i3-exit")["state"], "delivered")
        # An unknown outcome stays unknown and is not submitted again.
        answer = self.codex_exchange("i3-unknown", wait_seconds=1, end=False)
        with patch.object(sessions, "submit", return_value={"ok": False, "status": "unknown", "outcome": "unknown",
                                                             "error_code": "CODEX_TIMEOUT"}) as calls:
            messages.handle(self.root, "deliver", answer)
            self.overdue("i3-unknown")
            self.cli(["msg", "inbox", "--as-client", "claude", "--as-session", CHAT_B])
            self.cli(["msg", "inbox", "--as-client", "claude", "--as-session", CHAT_B])
            self.assertEqual(calls.call_count, 1)
        self.assertEqual(late_reply.status(self.root, "i3-unknown")["state"], "unknown")
        # A reply the chat already read needs no wake; the row only records that the wait is over.
        answer = self.codex_exchange("i3-read", wait_seconds=1, end=False)
        with patch.object(sessions, "submit", return_value=dict(queued)) as calls:
            messages.handle(self.root, "deliver", answer)
            self.cli(["msg", "read", answer["id"], "--as-client", "codex", "--as-session", CODEX_CHAT])
            self.overdue("i3-read")
            self.cli(["msg", "inbox", "--as-client", "claude", "--as-session", CHAT_B])
            self.assertEqual(calls.call_count, 0)
        self.assertEqual(late_reply.status(self.root, "i3-read")["state"], "ended")

    def test_I1_a_late_reply_announced_by_the_hook_reports_its_source_and_time_to_the_replier(self):
        self.enable()
        self.start(pid=760)
        self.ask("i1-ask")
        self.assertEqual(self.answer("i1-ask", "i1-ans")["late_reply_wake"]["outcome"], "hook_signal_written")
        code, _, text, _ = self.file_changed()
        self.assertEqual((code, original_ids(text)), (2, ["i1-ans"]))
        self.read("i1-ans", session=CHAT)
        status = self.cli(["msg", "status", "i1-ans", "--as-client", "claude", "--as-session", CHAT_B])
        outcome = status["recipient_wake_outcome"]
        self.assertIs(outcome["woken"], True)
        self.assertEqual((outcome["reason"], outcome["wake_route"]), ("woken_realtime", "file-changed"))
        self.assertTrue(outcome["announced_at"])
        # Without an announcement the answer stays unknown (never woken=true without evidence).
        self.ask("i1-ask2")
        self.answer("i1-ask2", "i1-ans2")
        self.read("i1-ans2", session=CHAT)
        status = self.cli(["msg", "status", "i1-ans2", "--as-client", "claude", "--as-session", CHAT_B])
        self.assertEqual(status["recipient_wake_outcome"]["woken"], "unconfirmed")

    def test_I2_a_signal_to_a_watching_chat_says_check_same_id_and_lists_the_reopen_fallback(self):
        self.enable()
        self.start(pid=770)
        outcome = self.send("i2-send")["recipient_wake_outcome"]
        self.assertIn(outcome["listener_state"], ("watch_expected", "live"))
        self.assertEqual((outcome["retry"], outcome["fallback"]), ("check_same_id", "on_next_start"))

    def test_N1_expired_machine_receipts_leave_both_inbox_views_and_stay_reachable(self):
        from src.runtime import wake_recovery
        self.send("n1-expired")
        self.send("n1-parked")
        self.send("n1-parked-read")
        ids = {}
        for mid, tag, reason in (("n1-expired", "expired", "recovery_window_ended"),
                                 ("n1-parked", "parked", "parked_static"),
                                 ("n1-parked-read", "parked", "parked_static")):
            ids[mid] = wake_recovery._emit_local_wake_receipt(self.root, self.item(mid), kind_tag=tag, reason=reason)
        self.read("n1-parked-read", session=CHAT)  # resolved since: its notice needs no action
        me = ["--as-client", "codex", "--as-session", SENDER]
        for extra in ([], ["--unread-only"]):
            listed = {m["id"] for m in self.cli(["msg", "inbox", *me, *extra])["messages"]}
            self.assertNotIn(ids["n1-expired"], listed, extra)
            self.assertNotIn(ids["n1-parked-read"], listed, extra)
            self.assertIn(ids["n1-parked"], listed, extra)  # an actionable exception stays visible
        shown = {m["id"] for m in self.cli(["msg", "inbox", *me, "--include-notices"])["messages"]}
        self.assertTrue(set(ids.values()) <= shown)
        status = self.status("n1-expired")
        listed = {n["id"]: n["event"] for n in status["xdev_notices"]}  # the send may also have parked it first
        self.assertEqual(listed[ids["n1-expired"]], "expired")


if __name__ == "__main__":
    unittest.main()
