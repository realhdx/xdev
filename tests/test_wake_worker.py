"""An idle sender and a temporarily sleeping native receiver, in separate processes."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from src.adapters import caller_context, inprocess_cli
from src.runtime import wake_worker


HOST = """
import json, pathlib, sys
root = pathlib.Path(sys.argv[1])
notice = json.loads(sys.stdin.buffer.read())
result = {key: notice[key] for key in ('protocol', 'client', 'session', 'message_id', 'notice_id')}
if (root / 'available').exists():
    with (root / 'admitted').open('a') as stream:
        print(notice['message_id'], file=stream)
    result.update(status='accepted', placement='current_turn')
else:
    result.update(status='requires_activation', placement='unknown')
print(json.dumps(result))
"""


class RecoveryWorkerTests(unittest.TestCase):
    def lease_root(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "state").mkdir()
        with closing(sqlite3.connect(root / "state/wake-recovery.sqlite3")):
            pass
        return root

    def test_recycled_pid_and_unknown_identity(self):
        root = self.lease_root()
        self.assertTrue(wake_worker._process_birth(os.getpid()))
        with patch.object(wake_worker, "_process_birth", return_value="boot-A:10"):
            self.assertTrue(wake_worker._claim(root, "first"))
            self.assertFalse(wake_worker._claim(root, "duplicate"))
        with patch.object(wake_worker, "_process_birth", return_value=None):
            self.assertFalse(wake_worker._claim(root, "unconfirmed"))
        with patch.object(wake_worker, "_process_birth", return_value="boot-B:10"):
            self.assertTrue(wake_worker._claim(root, "after-restart"))
            wake_worker._release(root, "first")
            self.assertFalse(wake_worker._renew(root, "first"))
            self.assertTrue(wake_worker._renew(root, "after-restart"))
            self.assertFalse(wake_worker._claim(root, "duplicate"))

    def test_live_legacy_lease_waits_until_renewed_or_expired(self):
        root = self.lease_root()
        with closing(wake_worker._db(root)) as db, db:
            db.execute("CREATE TABLE worker_lease (singleton INTEGER PRIMARY KEY, owner TEXT, expiry REAL, pid INTEGER)")
            db.execute("INSERT INTO worker_lease VALUES (1,?,?,?)", ("old", time.time() + 180, os.getpid()))
        self.assertFalse(wake_worker._claim(root, "new"))
        self.assertTrue(wake_worker._renew(root, "old"))
        with closing(wake_worker._db(root)) as db, db:
            self.assertEqual(db.execute("SELECT owner,pid,birth FROM worker_process").fetchone(),
                             ("old", os.getpid(), wake_worker._process_birth(os.getpid())))
            db.execute("UPDATE worker_lease SET expiry=0")
        self.assertTrue(wake_worker._claim(root, "new"))

    def test_scheduler_owns_handoff_before_caller_exits(self):
        root = self.lease_root()
        self.assertTrue(wake_worker._claim(root, "handoff", scheduled=True))
        self.assertFalse(wake_worker._claim(root, "racing"))
        with patch("src.runtime.wake_recovery.next_due", return_value=time.time()), patch.object(wake_worker, "run") as run:
            wake_worker._scheduled(root)
            run.assert_called_once_with(root, "handoff")
            self.assertTrue(wake_worker._renew(root, "handoff"))
            self.assertFalse(wake_worker._claim(root, "racing"))

    def test_installed_task_follows_stable_launcher_and_preview_has_another_name(self):
        root = self.lease_root()
        (root / "launch.py").touch()
        isolated_name = wake_worker._task_name(root)
        script = root / "releases" / ("a" * 64) / "src/runtime/wake_worker.py"
        with patch.object(wake_worker, "__file__", str(script)):
            self.assertEqual(wake_worker._task_arguments(root), ["-I", "-B", str(root/"launch.py"), "_wake-scheduled"])
            self.assertNotEqual(wake_worker._task_name(root), isolated_name)

    def test_send_resumes_a_sleeping_receiver_without_a_sender_status_call(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        if sys.platform == "win32":
            # The production task is reusable across launches. This test's installation is temporary.
            task_tool = Path(os.environ["SystemRoot"]) / "System32/schtasks.exe"
            task = wake_worker._task_name(root)
            def remove_fixture_task():
                subprocess.run([str(task_tool), "/End", "/TN", task], capture_output=True, timeout=15)
                subprocess.run([str(task_tool), "/Delete", "/TN", task, "/F"], capture_output=True, timeout=15)
                if (root / "state/wake-recovery.sqlite3").is_file():
                    with closing(wake_worker._db(root)) as db:
                        identity = db.execute("SELECT pid,birth FROM worker_process WHERE singleton=1").fetchone()
                    deadline = time.monotonic() + 10
                    while identity and wake_worker._process_birth(identity[0]) == identity[1] and time.monotonic() < deadline:
                        time.sleep(.1)
            self.addCleanup(remove_fixture_task)
        host = root / "host.py"
        host.write_text(HOST, encoding="utf-8")
        (root / "config.json").write_text(json.dumps({"device": "desk", "session_receivers": {
            "reviewer": {"original": {"argv": [sys.executable, str(host), str(root)]}}
        }}), encoding="utf-8")
        sender = "session-00000000-0000-4000-8000-000000000001"
        with caller_context.bind_dsh(sender):
            initial = inprocess_cli.invoke(["msg", "send", "--to", "desk", "--client", "reviewer",
                                            "--session", "original", "--subject", "Handoff", "--text", "Please review.",
                                            "--id", "same-letter", "--intent", "request_action", "--one-way"], root=root)
        self.assertEqual(initial.get("delivery", {}).get("state"), "pending_wake", initial)
        self.assertTrue(initial["wake_recovery"]["scheduled"], initial)
        with patch("src.runtime.jobs.launch_user_worker", side_effect=AssertionError("Duplicate native launch")), ThreadPoolExecutor(4) as pool:
            states = set(pool.map(lambda _: wake_worker.ensure(root), range(8)))
            # A live host may be processing the only row between two simultaneous checks.
            self.assertTrue(states <= {"running", "unconfirmed", "no_work"}, states)
        (root / "available").touch()
        end = time.monotonic() + 35
        admitted = root / "admitted"
        while (not admitted.exists() or not admitted.read_text().strip()) and time.monotonic() < end:
            time.sleep(.1)
        self.assertTrue((root / "admitted").exists(), "No native wake while both chats were idle")
        self.assertEqual((root / "admitted").read_text().splitlines(), ["same-letter"])
        with caller_context.bind_dsh(sender):
            observation = inprocess_cli.invoke(["msg", "status", "same-letter"], root=root)
        self.assertNotIn(observation["delivery"]["state"], {"read", "replied"}, observation)
        # Allow the short-lived child to release its database handles before Windows removes the directory.
        while (root / "state/wake-recovery.sqlite3").is_file() and time.monotonic() < end:
            with closing(wake_worker._db(root)) as db:
                if not db.execute("SELECT 1 FROM worker_lease").fetchone():
                    break
            time.sleep(.1)
