"""R06 fix-all, views and guidance unit (Claude seat): one regression test per item.

Items: AG-04 view part, AG-05 (5A/5B/5C), AG-06 (6A-6D), Codex V01/A4, V02, V05, V08, V09, V10, O3, F1 view side.
Each test drives the real sender-side view code with synthetic inputs; no network, no real receiver.
"""
import json
import os
import shlex
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.cli import contact as cli_contact
from src.cli import main as cli_main
from src.runtime import session_relay

CHAT = "11111111-2222-3333-4444-555555555555"
T0 = "2026-12-15T01:00:00+00:00"


def at(seconds):
    from datetime import datetime, timedelta
    return (datetime.fromisoformat(T0) + timedelta(seconds=seconds)).isoformat()


def target(client="claude", **extra):
    return {"device": "station", "client": client, "session": CHAT, **extra}


def letter(state, submission, *, client="claude", tgt=None, observation=None, queried=None, record=None,
           intent="request_reply"):
    return {"id": "L1", "delivery": {"state": state, "record": record or {}},
            "recipient_observation": observation, "queried_at": queried or at(30),
            "dispatch": {"submission": submission, "recipient": tgt or target(client), "intent": intent}}


def guide(result, action="status"):
    cli_contact._guide_letter(result, SimpleNamespace(action=action, transport="local"))
    return result


class StatusMergeTest(unittest.TestCase):
    """V05 and O3: the second (wake-report) query never brings another letter's evidence, keeps a newer read, and
    the route order does not decide whether the wake report is asked for."""

    def test_V05_other_id_is_ignored_and_newer_read_kept(self):
        first = {"ok": True, "scope": "recipient_mailbox", "id": "L1", "received_at": at(0),
                 "host_placement": "original_session"}
        other = {"ok": True, "scope": "recipient_mailbox", "id": "B2", "received_at": at(0), "read_at": at(3),
                 "read_scope": "session", "wake_source": {"announced": True}}
        self.assertIs(cli_contact._merge_wake_report(first, other, "L1"), first)
        newer = {"ok": True, "scope": "recipient_mailbox", "id": "L1", "received_at": at(0), "read_at": at(3),
                 "read_scope": "session", "wake_source": {"announced": True, "first_route": "file-changed",
                                                          "first_announced_at": at(12)}}
        merged = cli_contact._merge_wake_report(first, newer, "L1")
        self.assertEqual(merged["read_at"], at(3))
        self.assertEqual(merged["host_placement"], "original_session")
        self.assertEqual(merged["wake_source"]["first_route"], "file-changed")

    def test_V05_invalid_wake_report_is_not_kept_and_conflicting_arrival_rejected(self):
        first = {"ok": True, "scope": "recipient_mailbox", "id": "L1", "received_at": at(0)}
        bad = {"ok": True, "scope": "recipient_mailbox", "id": "L1", "received_at": at(0),
               "wake_source": {"announced": "yes"}}
        self.assertNotIn("wake_source", cli_contact._merge_wake_report(first, bad, "L1"))
        moved = {"ok": True, "scope": "recipient_mailbox", "id": "L1", "received_at": at(50),
                 "wake_source": {"announced": True}}
        self.assertIs(cli_contact._merge_wake_report(first, moved, "L1"), first)

    def test_O3_github_first_still_asks_direct_once_for_the_same_id(self):
        calls = []
        read = {"ok": True, "scope": "recipient_mailbox", "id": "L1", "received_at": at(0), "read_at": at(20),
                "read_scope": "session"}

        def fake(root, route, command):
            calls.append((route, command.get("operation_id"), command["id"]))
            if route == "github":
                return {"ok": True, "status": "observed", "evidence": dict(read)}
            return {**read, "wake_source": {"announced": True, "first_route": "file-changed",
                                            "first_announced_at": at(5)}}

        command = {"op": "status", "id": "L1", "actor": target("codex"), "target": target()}
        with patch.object(cli_contact, "remote_or_local", side_effect=fake), \
                patch("src.runtime.mail_routes.candidates", return_value=("github", "direct")):
            chosen, _ = cli_contact.status_checks(Path("."), "github", command, automatic=True)
        from src.runtime import wake_source
        self.assertEqual(calls[-1], ("direct", wake_source.QUERY_V2, "L1"))
        self.assertEqual(len([c for c in calls if c[0] == "direct"]), 1)
        self.assertEqual(chosen["evidence"]["wake_source"]["first_route"], "file-changed")


class ClaudeAlternativesTest(unittest.TestCase):
    """AG-06 and V08: a Claude chat this letter has not reached gets workable alternatives in every such state."""

    def test_V08_claude_channel_is_claude_and_old_signal_without_time_is_unreached(self):
        out = {"woken": "unconfirmed", "retry": "check_same_id", "reason": "hook_signal_written"}
        self.assertTrue(cli_contact._claude_unreached(target(), "claude-channel", {"woken": False, "reason": "x"}))
        self.assertTrue(cli_contact._claude_unreached(target(), "claude", out, as_of=at(30), submission={}))
        fresh = {"native_attempt": {"observed_at": at(20)}}
        self.assertFalse(cli_contact._claude_unreached(target(), "claude", out, as_of=at(30), submission=fresh))

    def test_AG06_6A_submitted_queued_unknown_and_failed_get_alternatives(self):
        for state, sub in (("submitted", {"id": "L1", "client": "claude", "status": "broker_acknowledged"}),
                           ("queued", {"id": "L1", "client": "claude", "session_status": "queued_not_current"}),
                           ("unknown", {"id": "L1", "client": "claude"}),
                           ("failed", {"id": "L1", "client": "claude", "inbox_status": "failed"})):
            with self.subTest(state=state):
                res = guide(letter(state, sub))
                options = [o["option"] for o in res["follow_up"].get("alternatives", [])]
                self.assertIn("chat_reads_mailbox", options)
                self.assertIn("keep_checking_same_id", options)
                self.assertIsNot(res.get("recipient_wake_outcome", {}).get("woken"), True)

    def test_AG06_6B_blocked_report_keeps_the_pending_wake_outcome(self):
        sub = {"id": "L1", "client": "codex", "inbox_status": "received", "transport": "ssh"}
        obs = {"ok": True, "scope": "recipient_mailbox", "id": "L1", "received_at": at(0), "read_at": at(5),
               "read_scope": "device", "work_state": "blocked"}
        res = guide(letter("pending_wake", sub, client="codex", observation=obs))
        self.assertIn("recipient_wake_outcome", res)
        self.assertIsNot(res["recipient_wake_outcome"]["woken"], True)

    def test_AG06_6C_profile_with_spaces_is_quoted(self):
        home = r"C:\Users\Test User\.claude-slot-1"
        text = cli_contact._enable_hook_cmd(home)
        self.assertIn('"' + home + '"', text)
        self.assertEqual(shlex.split(text.replace("\\", "/"))[-1], home.replace("\\", "/"))

    def test_AG06_6D_antigravity_pending_gets_mailbox_and_sidecar_commands(self):
        attempt = {"transport": "local", "client": "antigravity", "status": "requires_activation",
                   "error_code": "ANTIGRAVITY_SIDECAR_NOT_ACTIVE", "outcome": "unconfirmed", "observed_at": at(0)}
        sub = {"id": "L1", "client": "antigravity", "inbox_status": "received", "transport": "ssh",
               "session_status": "requires_activation", "native_attempt": attempt}
        res = guide(letter("pending_wake", sub, client="antigravity"))
        options = {o["option"]: o for o in res["follow_up"].get("alternatives", [])}
        self.assertIn("chat_reads_mailbox", options)
        self.assertIn("renotify_after_sidecar", options)
        parser = cli_main._parser()
        for args in (options["chat_reads_mailbox"]["args"], options["chat_reads_mailbox"]["then_args"],
                     options["renotify_after_sidecar"]["args"]):
            parser.parse_args(args)  # each command exists in this version


class AcceptedViewTest(unittest.TestCase):
    """AG-04 view part: an unverified placement is never shown as 'accepted the notice', any client; past the
    take-up window it is said to be aged and alternatives follow."""

    def _antigravity(self, queried):
        attempt = {"transport": "local", "client": "antigravity", "status": "admitted", "outcome": "accepted",
                   "stage": "original_session", "placement": "unverified", "observed_at": at(0),
                   "delivery_mode": "queue"}
        sub = {"id": "L1", "client": "antigravity", "inbox_status": "received", "session_accepted": True,
               "session_status": "admitted", "native_attempt": attempt, "delivery_receipt": {"scope": "original_session"}}
        return guide(letter("accepted", sub, client="antigravity", queried=queried))

    def test_AG04_unverified_placement_wording_before_window(self):
        res = self._antigravity(at(30))
        self.assertEqual(res["recipient_wake_outcome"]["reason"], "admitted_placement_unverified")
        self.assertNotIn("accepted the notice", res["follow_up"]["confirmed"])
        self.assertIn("not verified", res["follow_up"]["confirmed"])
        self.assertNotIn("alternatives", res["follow_up"])

    def test_AG04_unverified_placement_ages_after_window_with_alternatives(self):
        res = self._antigravity(at(600))
        self.assertIn("More than 120 s", res["follow_up"]["confirmed"])
        self.assertEqual(res["follow_up"]["take_up_window"]["state"], "passed")
        self.assertIn("chat_reads_mailbox", [o["option"] for o in res["follow_up"]["alternatives"]])

    def test_AG04_recovered_admission_keeps_unverified_mark(self):
        sub = {"id": "L1", "client": "antigravity", "inbox_status": "received"}
        obs = {"ok": True, "scope": "recipient_mailbox", "id": "L1", "received_at": at(0),
               "host_placement": "original_session"}
        res = guide(letter("accepted", sub, client="antigravity", observation=obs, queried=at(600)))
        self.assertEqual(res["recipient_wake_outcome"].get("placement"), "unverified")
        self.assertNotIn("accepted the notice", res["follow_up"]["confirmed"])

    def test_AG04_relay_report_does_not_claim_admitted_for_unverified_placement(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "state").mkdir()
            settings = SimpleNamespace(root=Path(tmp), local="station")
            item = {"session_notification": {"status": "admitted", "placement": "unverified",
                                             "delivery_receipt": {"scope": "original_session"}}}
            receipt = session_relay._report(settings, "laptop", {"id": "L1", "sender_endpoint": None}, item)
            data = json.loads(receipt["text"])
            self.assertEqual((data["session_status"], data["placement"]), ("unknown", "unknown"))
            self.assertTrue(session_relay.valid_progress(data["session_status"], data["placement"]))


class ReplyAndWaitViewsTest(unittest.TestCase):
    """AG-05 and V02/V09/V01."""

    def test_AG05_5B_mailbox_received_reply_has_a_wake_outcome(self):
        sub = {"id": "L1", "client": "claude", "inbox_status": "received", "return_channel": "tool_result"}
        res = guide(letter("mailbox_received", sub))
        self.assertIn("recipient_wake_outcome", res)
        self.assertIsNot(res["recipient_wake_outcome"]["woken"], True)

    def test_AG05_5A_waited_reply_counts_like_status(self):
        msg = {"id": "R1", "kind": "reply", "reply_to": "L1", "received_at": at(30)}
        self.assertEqual(cli_contact._waited_reply(msg, "L1")["id"], "R1")
        self.assertIsNone(cli_contact._waited_reply({**msg, "kind": "receipt"}, "L1"))
        self.assertIsNone(cli_contact._waited_reply({**msg, "reply_to": "B2"}, "L1"))
        observed = {"ok": True, "scope": "recipient_mailbox", "id": "L1", "received_at": at(0), "read_at": at(5),
                    "read_scope": "session"}
        result = {"id": "L1", "status": "reply_received", "transport": "local", "client": "codex",
                  "sender_endpoint": target("claude"), "recipient_identity": target("codex")}
        with patch.object(cli_contact, "status_checks", return_value=(observed, [])), \
                patch("src.runtime.mail_contact.related_reply", return_value=None), \
                patch("src.runtime.mail_contact.confirmed_delivery", side_effect=lambda *a: (a[4], a[5])), \
                patch("src.runtime.mail_contact.identity", side_effect=lambda root, e: e), \
                patch("src.runtime.outbox.status", return_value={"ok": True, "status": "outbound_status"}):
            view = cli_main._reply_view(Path("."), SimpleNamespace(id="L1", as_device=False), result, msg)
        self.assertEqual(view["delivery"]["state"], "replied")
        self.assertEqual(view["delivery"]["record"]["reply"]["id"], "R1")
        self.assertEqual(view["recipient_observation"], observed)
        self.assertIn("queried_at", view)

    def test_V02_receipt_does_not_answer_and_only_the_waiter_reopens(self):
        self.assertFalse(cli_main._answers({"kind": "receipt", "reply_to": "L1"}, "L1"))
        self.assertFalse(cli_main._answers({"kind": "reply", "reply_to": "L1", "withdrawn_at": at(1)}, "L1"))
        self.assertTrue(cli_main._answers({"kind": "reply", "reply_to": "L1"}, "L1"))
        row = {"endpoint": {"client": "claude", "session": CHAT}}
        with patch("src.runtime.late_reply.status", return_value=row):
            self.assertTrue(cli_main._late_reply_owner(Path("."), "L1", target("claude")))
            self.assertFalse(cli_main._late_reply_owner(Path("."), "L1", {**target("claude"), "session": "other"}))
            self.assertFalse(cli_main._late_reply_owner(Path("."), "L1", None))

    def test_V09_failed_probe_uses_retained_record(self):
        record = {"received_at": at(0), "read_at": at(5)}
        res = {"id": "L1", "recipient_observation": {"ok": False, "status": "unconfirmed"},
               "delivery": {"state": "read", "record": record}}
        kept = cli_contact._verdict_observation(res, "L1")
        self.assertEqual((kept["read_at"], kept["read_scope"], kept["id"]), (at(5), "session", "L1"))
        # A live snapshot without a read takes the retained session read; a live device read is never upgraded.
        res["recipient_observation"] = {"ok": True, "scope": "recipient_mailbox", "id": "L1", "received_at": at(0)}
        kept = cli_contact._verdict_observation(res, "L1")
        self.assertEqual((kept["read_at"], kept["read_scope"]), (at(5), "session"))
        res["recipient_observation"] = {"ok": True, "scope": "recipient_mailbox", "id": "L1", "received_at": at(0),
                                        "read_at": at(2), "read_scope": "device"}
        kept = cli_contact._verdict_observation(res, "L1")
        self.assertEqual((kept["read_at"], kept["read_scope"]), (at(2), "device"))

    def test_V09_first_reply_bounds_take_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "state").mkdir()
            db = sqlite3.connect(root / "state" / "messages.sqlite3")
            db.execute("CREATE TABLE messages (seq INTEGER PRIMARY KEY, id TEXT, reply_to TEXT, kind TEXT, "
                       "received_at TEXT, sender_endpoint TEXT, recipient_identity TEXT, withdrawn_at TEXT)")
            author, recipient = target("codex"), target("claude")
            for i, (mid, when) in enumerate((("R1", at(20)), ("R2", at(360)))):
                db.execute("INSERT INTO messages VALUES (?,?,?,?,?,?,?,NULL)",
                           (i + 1, mid, "L1", "reply", when, json.dumps(recipient), json.dumps(author)))
            db.commit()
            db.close()
            first = cli_contact._first_reply(root, "L1", author, recipient)
        self.assertEqual(first, {"id": "R1", "received_at": at(20)})


if __name__ == "__main__":
    unittest.main()
