import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from pathlib import Path
import sqlite3
import sys
import tempfile
from threading import Event
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from src.adapters import official_channel as channel
from src.runtime import jobs, wake_worker


def _over_max_path(path):
    """Windows MAX_PATH: 260 UTF-16 code units including the trailing NUL (the test's own check, not the product's)."""
    return os.name == "nt" and len(os.path.abspath(str(path)).encode("utf-16-le")) // 2 >= 260


def _own_path(path):
    """The test's own file access to a per-chat legacy marker. A deep temp root (for example a long guarded-runner
    label) puts that leaf past MAX_PATH, where a plain touch() fails; the extended-length form reaches it. Only
    the test's own helper uses this; product calls keep the ordinary path."""
    raw = os.path.abspath(str(path))
    if os.name != "nt" or raw.startswith("\\\\?\\"):
        return Path(raw)
    return Path("\\\\?\\UNC\\" + raw[2:] if raw.startswith("\\\\") else "\\\\?\\" + raw)


class CompactHookTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.host = {"engine_pid": 987654, "engine_start": 123456}
        self.enterContext(patch.object(channel, "_own_host", return_value=self.host))
        self.first, self.second = str(uuid4()), str(uuid4())
        depth_leaf = self.root / "state/official-channels/claude/bindings" / (channel._hook_prefix(self.host) + "x.hook")
        if _over_max_path(depth_leaf):
            # Even the fixed depth leaf is past MAX_PATH: by design every new registration then reports
            # CHANNEL_SHORTER_ROOT_REQUIRED (documented ~140-character root limit), so no scenario here can be built.
            self.skipTest(f"temp root too deep for any Channels registration ({len(str(self.root))} characters)")

    def register(self, session):
        return channel.register_hook(self.root, "claude", {"hook_event_name": "SessionStart", "session_id": session})

    def test_deep_root_uses_fixed_leaf_and_keeps_exact_identity(self):
        empty = self.root / "state/official-channels/claude/bindings" / (channel._hook_prefix(self.host) + self.first + ".hook")
        self.root /= "r" * max(1, 269 - len(str(empty)) - 1)
        directory = self.root / "state/official-channels/claude/bindings"
        self.assertGreater(len(str(directory / (channel._hook_prefix(self.host) + self.first + ".hook"))), 259)
        self.assertLess(len(str(directory / "sessions.hook-journal")), 260)
        self.assertTrue(self.register(self.first)["ok"])
        self.assertTrue(self.register(self.first)["ok"])
        self.assertEqual(channel.current_binding(self.root, "claude", strict=True)["session"], self.first)
        markers = {p.name for p in directory.glob("*.hook")}
        if os.name == "nt":
            self.assertEqual(markers, {"sessions.hook", channel._hook_prefix(self.host) + "x.hook"})
            self.assertNotIn(channel._hook_prefix(self.host) + self.first + ".hook", markers)
        else:
            self.assertIn("sessions.hook", markers)

    def test_legacy_hook_or_json_only_keeps_an_earlier_declaration(self):
        bindings = channel._base(self.root, "claude") / "bindings"
        value = {"schema": channel.SCHEMA, "client": "claude", "session": self.first, **self.host,
                 "source": "official_session_start_hook"}
        channel._atomic(bindings / f"{self.host['engine_pid']}.json", value)
        old = _own_path(bindings / (channel._hook_prefix(self.host) + self.first + ".hook"))
        old.touch()
        self.addCleanup(old.unlink, missing_ok=True)  # before TemporaryDirectory's rmtree, which cannot reach it
        self.assertEqual(channel.current_binding(self.root, "claude", strict=True)["session"], self.first)
        self.assertFalse((bindings / "sessions.hook").exists())
        old.unlink()
        self.assertFalse(self.register(self.second)["ok"])
        with self.assertRaisesRegex(ValueError, "multiple chats"):
            channel.current_binding(self.root, "claude", strict=True)
        self.host["engine_start"] += 1
        self.assertTrue(self.register(self.second)["ok"])
        self.assertEqual(channel.current_binding(self.root, "claude", strict=True)["session"], self.second)

    def test_legacy_conflict_and_concurrent_new_declarations_fail_closed(self):
        bindings = channel._base(self.root, "claude") / "bindings"
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(self.register, [self.first, self.second] * 2))
        self.assertIsNone(channel.current_binding(self.root, "claude"))
        self.assertFalse(self.register(self.first)["ok"])
        self.host["engine_start"] += 1
        marker = _own_path(bindings / (channel._hook_prefix(self.host) + self.second + ".hook"))
        marker.touch()
        self.addCleanup(marker.unlink, missing_ok=True)  # before TemporaryDirectory's rmtree, which cannot reach it
        self.assertFalse(self.register(self.first)["ok"])

    def test_corrupt_hook_store_cannot_select_a_chat(self):
        self.assertTrue(self.register(self.first)["ok"])
        store = self.root / "state/official-channels/claude/bindings/sessions.hook"
        store.write_bytes(b"bad")
        self.assertIsNone(channel.current_binding(self.root, "claude"))
        with self.assertRaisesRegex(ValueError, "verify channel hook"):
            channel.current_binding(self.root, "claude", strict=True)
        self.assertEqual(store.read_bytes(), b"bad")

    def test_current_and_legacy_markers_retain_both_conflicting_declarations(self):
        self.assertTrue(self.register(self.first)["ok"])
        self.assertFalse(self.register(self.second)["ok"])
        bindings = self.root / "state/official-channels/claude/bindings"
        prefix = channel._hook_prefix(self.host)
        names = {p.name for p in bindings.iterdir()}
        legacy = {prefix + s + ".hook" for s in (self.first, self.second)}
        if _over_max_path(bindings / (prefix + self.first + ".hook")):
            # Deep temp root: per-chat legacy leaves would pass MAX_PATH, so the product writes the fixed depth leaf
            # (x) beside the ambiguity fence (a), as test_deep_root_uses_fixed_leaf_and_keeps_exact_identity expects.
            self.assertTrue({prefix + "x.hook", prefix + "a.hook"} <= names, names)
            self.assertFalse(legacy & names, names)
        else:
            self.assertTrue(legacy | {prefix + "a.hook"} <= names, names)
        # Either way the hook store keeps both conflicting declarations.
        with closing(sqlite3.connect((bindings / "sessions.hook").as_uri() + "?mode=ro", uri=True)) as db:
            self.assertEqual({row[0] for row in db.execute("SELECT session FROM hooks")}, {self.first, self.second})
        self.assertIsNone(channel.current_binding(self.root, "claude"))


@unittest.skipUnless(sys.platform == "win32", "Windows signed-in user scheduler")
class RehearsalWakeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="xdev-rehearsal-"))).resolve()
        self.marker = self.root / "state/product/wake-rehearsal.json"
        self.marker.parent.mkdir(parents=True)
        self.marker.write_text(json.dumps({"schema": 1, "root": os.path.normcase(str(self.root))}))
        self.name = wake_worker._task_name(self.root)
        self.base = Path(sys.executable).resolve().parent
        self.args = wake_worker._task_arguments(self.root)
        self.db = self.root / "state/wake-recovery.sqlite3"
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TABLE wakes (state TEXT,route TEXT)")

    def test_opt_in_does_not_follow_copies_or_the_daily_location(self):
        self.assertTrue(wake_worker._rehearsal(self.root))
        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.root.parent)}):
            daily = self.root.parent / "CrossDeviceCollab"
            self.assertFalse(wake_worker._rehearsal(daily))
        self.marker.write_text(json.dumps({"schema": 1, "root": "another-root"}))
        self.assertFalse(wake_worker._rehearsal(self.root))
        self.marker.unlink()
        self.assertFalse(wake_worker._rehearsal(self.root))

    def test_unreadable_and_inflight_work_never_delete(self):
        with patch.object(jobs, "remove_rehearsal_worker") as remove:
            for state in ("pending", "claimed"):
                with closing(sqlite3.connect(self.db)) as db, db:
                    db.execute("DELETE FROM wakes")
                    db.execute("INSERT INTO wakes VALUES (?, 'local')", (state,))
                wake_worker._clear_drained_task(self.root)
            self.db.write_bytes(b"corrupt")
            wake_worker._clear_drained_task(self.root)
            remove.assert_not_called()

    def test_racing_letter_commits_and_its_registration_follows_the_final_delete(self):
        entered, writing, finished = Event(), Event(), Event()
        def admit():
            self.assertTrue(entered.wait(5))
            with closing(sqlite3.connect(self.db, timeout=8)) as db, db:
                db.execute("INSERT INTO wakes VALUES ('pending','local')")
            writing.set()
            wake_worker._register_rehearsal(self.root, start=True)
        def unregister(*args):
            entered.set()
            self.assertTrue(writing.wait(5))
            self.assertFalse(finished.wait(.15))
        with (ThreadPoolExecutor(1) as pool, patch.object(jobs, "remove_rehearsal_worker", side_effect=unregister),
              patch.object(jobs, "launch_user_worker", side_effect=lambda *a, **kw: finished.set())):
            new_mail = pool.submit(admit)
            wake_worker._clear_drained_task(self.root)
            new_mail.result(5)
            self.assertTrue(finished.is_set())
        with patch.object(jobs, "remove_rehearsal_worker") as remove:
            wake_worker._clear_drained_task(self.root)
            remove.assert_not_called()

    def test_scheduler_only_removes_its_exact_tagged_task_after_drain(self):
        if os.environ.get("XDEV_REAL_SCHEDULER_OPT_IN") != "1":
            self.skipTest("Requires XDEV_REAL_SCHEDULER_OPT_IN=1 isolated real-scheduler verification")
        self.assertEqual(jobs._lookup_task(self.name), "Absent")
        self.addCleanup(jobs.remove_rehearsal_worker, self.name, self.base, self.args)
        def register(until):
            jobs.launch_user_worker(self.name, self.base, self.args, reusable=True,
                                    resume_at_logon=True, rehearsal_until=until, start=False)
        register(time.time() + 86400)
        deadline = time.time() + wake_worker.REHEARSAL_LIFETIME
        register(deadline)
        description = jobs._scheduler(
            f"$s=New-Object -ComObject Schedule.Service; $s.Connect(); $d=$s.GetFolder('\\').GetTask('{self.name}').Definition; "
            "$d.RegistrationInfo.Source; $d.Settings.DeleteExpiredTaskAfter; $d.Triggers.Item(1).EndBoundary")
        self.assertIn("xdev.wake-rehearsal.v1", description)
        self.assertIn("PT1M", description)
        self.assertAlmostEqual(datetime.fromisoformat(description.splitlines()[-1]).timestamp(), deadline, delta=1)
        with self.assertRaises(RuntimeError):
            jobs.launch_user_worker(self.name, self.base, [*self.args, "wrong-action"], reusable=True,
                                    resume_at_logon=True, rehearsal_until=time.time() + 3600, start=False)
        jobs.remove_rehearsal_worker(self.name, self.base, [*self.args, "wrong-action"])
        self.assertNotEqual(jobs._lookup_task(self.name), "Absent")
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("INSERT INTO wakes VALUES ('pending', 'local')")
        wake_worker._clear_drained_task(self.root)
        self.assertNotEqual(jobs._lookup_task(self.name), "Absent")
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE wakes SET state='wake_accepted'")
        wake_worker._clear_drained_task(self.root)
        self.assertEqual(jobs._lookup_task(self.name), "Absent")
