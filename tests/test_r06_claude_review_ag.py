"""R06 regressions from Antigravity's ring review of the Claude delta (fixall\\review_claude\\review.md, 12-15).

RV-CLAUDE-01: a manual re-notify (sessions.submit, queue) of a letter whose notice row already exists writes a
'resignal', never a second 'arrival'; a later claim must not report a realtime wake from it.
RV-CLAUDE-02: the real relay entry (_receive) marks an Antigravity sidecar acceptance as placement 'unverified', so the
strict v1 report says unknown/unknown instead of admitted/original_session.
Probe 1A (same-id resend after the first claim was lost) is kept as a control: the resend writes no new pulse or
signal, so the later claim is the letter's own arrival reminder (60 s, inside the 120 s window) and stays a wake.
"""
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import test_r06_status_honesty as R
from test_claude_wake_routes import CHAT
from src.adapters import antigravity, sessions
from src.runtime import session_relay


class _Harness(R._Round4Helpers, R.Local):
    def runTest(self):
        pass

    def verdict(self, mid):
        out = self.status(mid)["recipient_wake_outcome"]
        return out.get("woken"), out.get("reason")

    def signals(self):
        with closing(sqlite3.connect(self.root / "state" / "messages.sqlite3")) as db:
            return db.execute("SELECT seq, at, kind FROM claude_hook_signals ORDER BY seq").fetchall()


class ReceiverReviewTests(unittest.TestCase):
    def _run(self, body):
        h = _Harness()
        h.setUp()
        try:
            h.enable()
            h.start(pid=2201)
            h.move_supply(600)
            return body(h)
        finally:
            h.tearDown()

    def test_RV01_manual_renotify_after_lost_claim_is_a_resignal_not_a_wake(self):
        def body(h):
            h.send("rv01-renotify")
            h.own_signal_lost()
            h.move_received("rv01-renotify", 60.0)
            sessions.submit(h.root, "rv01-renotify", CHAT, client="claude", selected_mode="queue")
            kinds = [k for _, _, k in h.signals()]
            h.file_changed()
            h.read("rv01-renotify")
            return kinds, h.verdict("rv01-renotify")
        kinds, verdict = self._run(body)
        self.assertEqual(kinds[-1], "resignal")
        self.assertIsNot(verdict[0], True, verdict)

    def test_RV01_control_same_id_resend_writes_nothing_and_the_arrival_claim_stays_a_wake(self):
        def body(h):
            h.send("rv01-resend")
            h.own_signal_lost()
            before = h.signals()
            h.move_received("rv01-resend", 60.0)
            h.send("rv01-resend")
            after = h.signals()
            h.file_changed()
            h.read("rv01-resend")
            return before, after, h.verdict("rv01-resend")
        before, after, verdict = self._run(body)
        self.assertEqual(before, after)  # the resend wrote no new signal
        self.assertEqual(verdict, (True, "woken_realtime"))


class RelayReviewTests(unittest.TestCase):
    def test_RV02_real_relay_entry_reports_unknown_for_an_unverified_sidecar_placement(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "x"
            root.mkdir()
            pw, kf = root / "r.pw", root / "p.key"
            pw.write_text("testpw\n", encoding="utf-8")
            kf.write_text("ab" * 32 + "\n", encoding="ascii")
            (root / "config.json").write_text(json.dumps({
                "device": "station",
                "peers": {"laptop": {"host": "127.0.0.1"}},
                "session_relay": {
                    "url": "nats://127.0.0.1:4222", "user": "u", "password_file": str(pw),
                    "peers": {"laptop": {"key_file": str(kf), "receiver_apps": ["antigravity"]}},
                },
            }), encoding="utf-8")
            settings = session_relay._Settings(root)
            env = {
                "envelope_version": 2, "kind": "message", "id": "rv02-ag", "from": "laptop", "to": "station",
                "subject": "S", "text": "T", "communication_intent": "request_reply",
                "sender_endpoint": {"device": "laptop", "client": "codex", "session": "11111111-1111-4111-8111-111111111111"},
                "recipient_identity": {"device": "station", "client": "antigravity", "session": CHAT},
                "recipient_endpoint": {"device": "station", "client": "antigravity", "session": CHAT, "delivery": "queue"},
            }
            notice = {"id": "rv02-ag", "client": "antigravity", "session": CHAT}
            fake = lambda *a, **kw: {
                "ok": True, "status": "admitted", "outcome": "accepted", "client": "antigravity", "session": CHAT,
                "message_id": "rv02-ag", "delivery_mode": "queue", "admission_evidence": "native_original_session_notice",
                "native_write_confirmed": True, "delivery_scope": "original_session", "model_status": "unverified",
            }
            with patch.object(antigravity, "submit", side_effect=fake):
                item = session_relay._receive(settings, "laptop", env, notice, request_report=True)
            self.assertEqual(item["session_notification"].get("placement"), "unverified")
            report = json.loads(item["_report"]["text"])
            self.assertEqual((report["session_status"], report["placement"]), ("unknown", "unknown"))

    def test_RV02_a_verified_client_keeps_its_original_session_report(self):
        result = {"status": "admitted", "delivery_receipt": {"scope": "original_session"}}
        session_relay._mark_unverified_placement(result, "codex")
        self.assertNotIn("placement", result)


if __name__ == "__main__":
    unittest.main()
