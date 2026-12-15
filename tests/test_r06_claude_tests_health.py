"""Test-suite health regressions (fa-claude-tests, 2026-12-15).

1. CR8_1 flake: test_CR8_1_relay_and_github_routes_under_ledger_busy saw notify_calls 1 != 0 once in a module run.
   Measured cause (sweep stress trace): the one-way bounded re-read in wake_recovery._legacy_admission checks its 3.5 s
   deadline only between busy attempts; under CPU load its last attempt was still waiting at 4.23 s, the test's bare
   4.2 s timer released the lock under it, the read succeeded and the wake was granted. The lock helper now releases
   an outlasting hold no earlier than admission's return. The regression below makes the overrun deterministic
   (admission's pre-loop step takes 1.0 s, so the re-read runs until ~4.5 s): with the old helper it fails every time.
2. WinError 145 in deploy.test_paired_folder_mail: a live wake worker renewing its lease during TemporaryDirectory
   cleanup re-created state/wake-recovery.sqlite3. wake_worker._renew/_release no longer create a missing ledger.
"""
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import tests.test_r7_delivery_and_wake_hardening as r7
from src.adapters import mail_arrival, sessions
from src.runtime import session_relay, wake_recovery, wake_worker


class CR81HoldOutlastsOverrunningReReadTests(r7.R7BaseTestCase):
    _hold = r7.R78Review8RegressionAndMutantLockTests._hold_lock_synced_at_admission
    _ledger = staticmethod(r7.R78Review8RegressionAndMutantLockTests._force_rollback_delete_ledger)

    def test_relay_one_way_ledger_busy_even_when_bounded_reread_overruns_hold_timer(self):
        with self.fresh_env("cr81_overrun") as (_base, root):
            pw_file, key_file = root / "relay.pw", root / "peer.key"
            pw_file.write_text("secretpw\n", encoding="utf-8")
            key_file.write_text("ab" * 32 + "\n", encoding="ascii")
            (root / "config.json").write_text(json.dumps({
                "device": "station",
                "peers": {"peerbox": {"host": "127.0.0.1"}},
                "session_relay": {
                    "url": "nats://127.0.0.1:4222", "user": "station_u", "password_file": str(pw_file.resolve()),
                    "peers": {"peerbox": {"key_file": str(key_file.resolve()), "receiver_apps": ["claude"]}},
                },
            }), encoding="utf-8")
            lpath = self._ledger(root)
            settings = session_relay._Settings(root)
            mid = "cr81-overrun-inf"
            envelope = {
                "envelope_version": 2, "kind": "message", "id": mid,
                "from": "peerbox", "to": "station", "subject": "S", "text": "T",
                "communication_intent": "inform",
                "sender_endpoint": {"device": "peerbox", "client": "codex", "session": r7.SENDER_CHAT},
                "recipient_identity": {"device": "station", "client": "claude", "session": r7.CHAT_X},
                "recipient_endpoint": {"device": "station", "client": "claude", "session": r7.CHAT_X, "delivery": "queue"},
            }
            notice = {"id": mid, "client": "claude", "session": r7.CHAT_X}
            notify_calls = []
            orig_notify = sessions.notify
            orig_host_accepted = mail_arrival.host_accepted
            durations = []

            def slow_host_accepted(*a, **kw):
                time.sleep(1.0)  # pushes the 3.5 s re-read past the 4.2 s hold timer, as CPU load did
                return orig_host_accepted(*a, **kw)

            orig_legacy = wake_recovery._legacy_admission

            def timed_legacy(*a, **kw):
                t0 = time.monotonic()
                try:
                    return orig_legacy(*a, **kw)
                finally:
                    durations.append(time.monotonic() - t0)

            with patch.object(sessions, "notify",
                              side_effect=lambda *a, **kw: (notify_calls.append(1), orig_notify(*a, **kw))[1]), \
                    patch.object(mail_arrival, "host_accepted", side_effect=slow_host_accepted), \
                    patch.object(wake_recovery, "_legacy_admission", side_effect=timed_legacy):
                with self._hold(lpath, "BEGIN EXCLUSIVE", 4.2):
                    item = session_relay._receive(settings, "peerbox", envelope, notice, request_report=True)
            self.assertTrue(durations and durations[0] > 4.2, f"overrun not reproduced: {durations}")
            self.assertEqual(len(notify_calls), 0)
            self.assertEqual(item["session_notification"].get("diagnostic_code"), "wake_ledger_busy")
            self.assertEqual(item.get("wake_recovery", {}).get("status"), "unverified")
            self.assertNotIn("_report", item)


class S3M1BusyJournalHeldWhileTickRunsTests(r7.R7BaseTestCase):
    """S3_M1 flake (fa-claude-tests r7c9 run, 12-15): notify [1] != [] "host called while session-relay.sqlite3 was
    busy". The journal was held by a bare 2.0 s timer; a CPU-starved tick reached the journal read after it expired.
    Deterministic reproduction: the tick's admission step starts 2.5 s late."""
    _s3_due_local_letter = r7.R9UnifiedV21HardeningTests._s3_due_local_letter
    _s3_tick_spying_notify = r7.R9UnifiedV21HardeningTests._s3_tick_spying_notify
    _s3_m1_busy_aux_journal = r7.R9UnifiedV21HardeningTests._s3_m1_busy_aux_journal

    def test_relay_journal_still_busy_when_tick_reaches_it_late(self):
        orig_legacy = wake_recovery._legacy_admission

        def late_legacy(*a, **kw):
            time.sleep(2.5)
            return orig_legacy(*a, **kw)

        with patch.object(wake_recovery, "_legacy_admission", side_effect=late_legacy):
            self._s3_m1_busy_aux_journal("relay")


class WakeWorkerNeverRecreatesRemovedLedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="r06h_")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = self.tmp / "x"
        self.root.mkdir()
        self.enterContext(patch.dict(os.environ, {"XDEV_HOME": str(self.root), "XDEV_FORBID_REAL_SCHEDULER": "1",
                                                  "XDEV_NO_REAL_SCHEDULER": "1"}))

    def _remove_state(self):
        for attempt in range(20):
            try:
                shutil.rmtree(self.root / "state")
                return
            except FileNotFoundError:
                return
            except OSError:
                time.sleep(0.05)
        shutil.rmtree(self.root / "state")

    def test_renew_and_release_after_state_removed_do_not_recreate_it(self):
        token = "tok-health"
        self.assertTrue(wake_worker._claim(self.root, token))
        self.assertTrue(wake_worker._renew(self.root, token))
        self._remove_state()
        self.assertFalse(wake_worker._renew(self.root, token))
        wake_worker._release(self.root, token)
        self.assertFalse((self.root / "state").exists(), "a removed installation's state/ was re-created")

    def test_running_worker_stops_after_its_folder_is_removed_without_recreating_state(self):
        token = "tok-run"
        with closing(wake_recovery._open(self.root)) as db, db:
            now = time.time()
            db.execute("INSERT INTO wakes(id,route,peer,notice,state,due,expires,probes) VALUES (?,?,?,?,?,?,?,0)",
                       ("later", "local", "station", "{}", "pending", now + 3600, now + 7200))
        self.assertIsNotNone(wake_recovery.next_due(self.root, routes=wake_worker.ROUTES))
        self.assertTrue(wake_worker._claim(self.root, token))
        errors = []

        def body():
            try:
                wake_worker.run(self.root, token)
            except BaseException as exc:  # noqa: BLE001 - recorded for the assertion below
                errors.append(exc)

        with patch.object(wake_worker, "POLL_SECONDS", 0.2), patch.object(wake_worker, "ensure", return_value="no_work"):
            th = threading.Thread(target=body, daemon=True)
            th.start()
            time.sleep(0.6)
            self.assertTrue(th.is_alive(), "worker should be polling its future-due wake")
            self._remove_state()
            th.join(timeout=5.0)
        self.assertFalse(th.is_alive(), "worker kept running after its folder was removed")
        # Exiting through a read error on the vanished ledger is acceptable; anything else is not.
        self.assertTrue(all(isinstance(e, (sqlite3.Error, OSError)) for e in errors), errors)
        self.assertFalse((self.root / "state").exists(), "the worker re-created state/ after removal")


if __name__ == "__main__":
    unittest.main()
