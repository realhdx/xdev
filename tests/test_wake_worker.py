"""An idle sender and a temporarily sleeping native receiver, in separate processes."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from src.adapters import caller_context, inprocess_cli
from src.runtime import jobs, wake_worker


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


_CHILD_SCHED_WRAPPER = """
import json, pathlib, re, sys
from unittest.mock import patch
from src.runtime import jobs

sched_file = pathlib.Path(sys.argv[1])
worker_script = sys.argv[2]
sys.argv = sys.argv[2:]

def _load():
    return json.loads(sched_file.read_text(encoding="utf-8")) if sched_file.is_file() else {}

def _save(data):
    sched_file.write_text(json.dumps(data), encoding="utf-8")

def _no_sched(script):
    m = re.search(r"-TaskName '([^']+)'", script)
    if m and "Get-ScheduledTask" in script:
        item = _load().get(m.group(1))
        return item["state"] if item else "Absent"
    raise AssertionError("Real Windows Task Scheduler is forbidden in tests")

def _fake_launch(name, base, argv, *, reusable=False, resume_at_logon=False, rehearsal_until=None, start=True):
    data = _load()
    data[name] = {"base": str(pathlib.Path(base)), "argv": list(argv),
                  "source": "xdev.wake-rehearsal.v1" if rehearsal_until is not None else "", "state": "Ready"}
    _save(data)

def _fake_remove(name, base, argv):
    data = _load()
    existing = data.get(name)
    if (existing and existing["source"] == "xdev.wake-rehearsal.v1"
            and existing["base"] == str(pathlib.Path(base)) and existing["argv"] == list(argv)):
        data.pop(name, None)
        _save(data)

import runpy
with patch.object(jobs, "_scheduler", side_effect=_no_sched), \\
     patch.object(jobs, "launch_user_worker", side_effect=_fake_launch), \\
     patch.object(jobs, "remove_rehearsal_worker", side_effect=_fake_remove):
    runpy.run_path(worker_script, run_name="__main__")
"""


class RecoveryWorkerTests(unittest.TestCase):
    def setUp(self):
        self._sched_dir = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="xdev-fake-sched-")))
        self._sched_file = self._sched_dir / "tasks.json"
        self._sched_file.write_text("{}", encoding="utf-8")
        self._children = []

        def load_tasks():
            return json.loads(self._sched_file.read_text(encoding="utf-8")) if self._sched_file.is_file() else {}

        def save_tasks(data):
            self._sched_file.write_text(json.dumps(data), encoding="utf-8")

        def fake_scheduler(script):
            match = re.search(r"-TaskName '([^']+)'", script)
            if match and "Get-ScheduledTask" in script:
                item = load_tasks().get(match.group(1))
                return item["state"] if item else "Absent"
            raise AssertionError("Real Windows Task Scheduler is forbidden in tests")

        def fake_launch(name, base, argv, *, reusable=False, resume_at_logon=False,
                        rehearsal_until=None, start=True):
            data = load_tasks()
            if rehearsal_until is not None:
                if not resume_at_logon or not re.fullmatch(r"CrossDeviceCollab-Wake-[a-f0-9]{16}", name):
                    raise ValueError("Expected a root-scoped rehearsal wake task")
                existing = data.get(name)
                if existing and (existing["base"] != str(Path(base)) or existing["argv"] != list(argv)
                                 or existing["source"] != "xdev.wake-rehearsal.v1"):
                    raise RuntimeError("Windows Task Scheduler did not accept the job")
            boundary = (datetime.fromtimestamp(rehearsal_until, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                        if rehearsal_until is not None else "")
            data[name] = {
                "base": str(Path(base)),
                "argv": list(argv),
                "source": "xdev.wake-rehearsal.v1" if rehearsal_until is not None else "",
                "end_boundary": boundary,
                "state": "Ready",
            }
            save_tasks(data)
            if start:
                py_flags = [a for a in argv if a in ("-I", "-B")]
                rest = [a for a in argv if a not in ("-I", "-B")]
                env = dict(os.environ)
                repo_root = str(Path(__file__).resolve().parents[1])
                env["PYTHONPATH"] = repo_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
                # Omit -I so PYTHONPATH reaches the isolated child test wrapper while keeping -B.
                cmd = [sys.executable, "-B", "-c", _CHILD_SCHED_WRAPPER, str(self._sched_file), *rest]
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(base),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                self._children.append(proc)

        def fake_remove(name, base, argv):
            data = load_tasks()
            existing = data.get(name)
            if (existing and existing["source"] == "xdev.wake-rehearsal.v1"
                    and existing["base"] == str(Path(base)) and existing["argv"] == list(argv)):
                data.pop(name, None)
                save_tasks(data)

        def fake_detached_helper(root_arg, mode, token=None):
            if mode == "--launch-detached" and token:
                wake_worker._async_launch_entry(Path(root_arg), token, confirm_seconds=0.3)
            elif mode == "rearm":
                from src.runtime import wake_recovery
                wake_recovery.rearm_all_eligible(Path(root_arg))
            return "starting"

        self._load_tasks = load_tasks
        self._save_tasks = save_tasks
        self.enterContext(patch.object(jobs, "_scheduler", side_effect=fake_scheduler))
        self.enterContext(patch.object(jobs, "launch_user_worker", side_effect=fake_launch))
        self.enterContext(patch.object(jobs, "remove_rehearsal_worker", side_effect=fake_remove))
        self.enterContext(patch.object(wake_worker, "_spawn_detached_helper", side_effect=fake_detached_helper))
        self.addCleanup(wake_worker.wait_async_launches)

        def cleanup_children():
            for proc in self._children:
                if proc.poll() is None:
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5)

        self.addCleanup(cleanup_children)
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
        self.exercise_sleeping_receiver(rehearsal=False)

    @unittest.skipUnless(sys.platform == "win32", "Windows Task Scheduler")
    def test_rehearsal_wakes_once_and_unregisters_after_the_queue_drains(self):
        self.exercise_sleeping_receiver(rehearsal=True)

    def exercise_sleeping_receiver(self, *, rehearsal):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        if rehearsal:
            marker = root / "state/product/wake-rehearsal.json"
            marker.parent.mkdir(parents=True)
            marker.write_text(json.dumps({"schema": 1, "root": os.path.normcase(str(root.resolve()))}))
        if sys.platform == "win32":
            task = wake_worker._task_name(root)
            def remove_fixture_task():
                data = self._load_tasks()
                if task in data:
                    data.pop(task, None)
                    self._save_tasks(data)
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
        if rehearsal:
            deadline = time.monotonic() + 25
            while jobs._lookup_task(task) != "Absent":
                self.assertLess(time.monotonic(), deadline, "Drained rehearsal task is still registered")
                time.sleep(.2)
            self.assertEqual(jobs._lookup_task(task), "Absent")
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
        for proc in self._children:
            proc.wait(timeout=10)
