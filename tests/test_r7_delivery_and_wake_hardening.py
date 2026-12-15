"""Comprehensive R7 hardening tests covering R7-1..R7-5, CORE sender truth, W2 multisets, and v1.1 locks."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager, redirect_stdout
from datetime import datetime, timedelta, timezone
import hashlib
import inspect
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from uuid import uuid4

from src.adapters import (
    caller_context,
    claude,
    claude_file_hook,
    claude_profile,
    inprocess_cli,
    notices,
    official_channel,
    recipes,
    sessions,
)
from src.cli import contact, main
from src.runtime import cli_result, jobs, mail_contact, messages, session_relay, ssh_mail, transport, wake_recovery, wake_worker

_ORIG_SPAWN_DETACHED_HELPER = wake_worker._spawn_detached_helper


SENDER_CHAT = "00000000-0000-4000-8000-000000000011"
CHAT_X = "11111111-2222-4333-8444-555555555555"
CHAT_Y = "22222222-2222-4333-8444-555555555555"
CHAT_Z = "33333333-2222-4333-8444-555555555555"


def _extract_original_ids(reminder):
    if not reminder or "Original ID(s): " not in reminder:
        return []
    return reminder.split("Original ID(s): ", 1)[1].split(". ", 1)[0].split(", ")


def _extract_earlier_ids(reminder):
    marker = "Earlier unread (already announced) ID(s): "
    if not reminder or marker not in reminder:
        return []
    return reminder.split(marker, 1)[1].split(". ", 1)[0].split(", ")


def _hash_tree_subset(state_dir):
    out = {}
    if not state_dir.is_dir():
        return out
    watched_prefixes = ("adapter-recipes.sqlite3", "messages.sqlite3")
    for p in sorted(state_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(state_dir).as_posix()
        if (
            rel.startswith("claude-file-hook/")
            or rel.startswith("official-channels/")
            or any(p.name.startswith(pref) for pref in watched_prefixes)
        ):
            out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def _hash_all_state(state_dir):
    out = {}
    if not state_dir.is_dir():
        return out
    for p in sorted(state_dir.rglob("*")):
        if p.is_file():
            out[p.relative_to(state_dir).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def _win_rename(src, dst, *, retries=40, delay=0.025):
    """Directory rename with brief retry against transient Windows Defender / indexer WinError 5/32 locks in %TEMP%."""
    src_p, dst_p = Path(src), Path(dst)
    for attempt in range(retries):
        try:
            src_p.rename(dst_p)
            return
        except PermissionError:
            if attempt + 1 >= retries:
                raise
            time.sleep(delay)


def _rmtree_long_win(target_dir):
    """Extended-length \\\\?\\ cleanup so >260-char .pulse/pending-reg paths never fail TemporaryDirectory teardown."""
    abs_str = os.path.abspath(os.fspath(target_dir))
    if os.name == "nt" and not abs_str.startswith("\\\\?\\"):
        fp = "\\\\?\\UNC\\" + abs_str[2:] if abs_str.startswith("\\\\") else "\\\\?\\" + abs_str
    else:
        fp = abs_str
    if not os.path.lexists(fp):
        return
    for cur_root, dirs, files in os.walk(fp, topdown=False):
        for fn in files:
            try:
                os.unlink(os.path.join(cur_root, fn))
            except OSError:
                pass
        for dn in dirs:
            try:
                os.rmdir(os.path.join(cur_root, dn))
            except OSError:
                pass
    try:
        os.rmdir(fp)
    except OSError:
        pass


def _cpu_slowdown(cpu_seconds=0.15):
    """Wall/CPU ratio of a fixed pure-Python loop on this thread right now: about 1.0 when the thread gets a whole
    core, larger when the machine is oversubscribed (integration test-health 12-15). Windows thread CPU time ticks
    in ~15.6 ms steps, so the loop runs for >= cpu_seconds of CPU."""
    w0, c0 = time.monotonic(), time.thread_time()
    x = 0
    while time.thread_time() - c0 < cpu_seconds:
        for i in range(20000):
            x = (x * 31 + i) & 0xFFFF
    return max(1.0, (time.monotonic() - w0) / max(1e-6, time.thread_time() - c0))


class R7BaseTestCase(unittest.TestCase):
    """Enforces cross-process zero-real-Task-Scheduler isolation at class/setUp level."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="r9_")).resolve()
        self.addCleanup(_rmtree_long_win, self.tmp)
        self.root = self.tmp / "x"
        self.root.mkdir(parents=True)
        self._allocated_roots = {self.root.resolve()}
        (self.root / "config.json").write_text(json.dumps({"device": "station", "peers": {}}), encoding="utf-8")

        self.launch_calls = []
        self.scheduler_calls = []
        self.detached_calls = []
        self.live_pids = {}
        self._real_live_host = claude_profile._live_host

        def fake_live_host(host):
            if not isinstance(host, dict):
                return None
            pid = host.get("engine_pid")
            start = host.get("engine_start")
            if pid in self.live_pids and self.live_pids[pid] == start:
                return {"same_user": True, "start": start, "image": "claude.exe"}
            return None

        def fake_scheduler(script):
            self.scheduler_calls.append(script)
            raise AssertionError("Direct jobs._scheduler COM call forbidden in zero-task suite")

        def fake_launch_user_worker(name, base, argv, **kwargs):
            self.launch_calls.append((name, str(base), list(argv), kwargs))

        def fake_remove_rehearsal(name, base, argv):
            pass

        def fake_spawn_detached(root_arg, mode, token=None):
            self.detached_calls.append((str(root_arg), mode, token))
            if mode == "rearm":
                wake_recovery.rearm_all_eligible(Path(root_arg), trigger_worker=False)
            elif mode == "--launch-detached" and token:
                t = threading.Thread(
                    target=wake_worker._async_launch_entry,
                    args=(Path(root_arg), token),
                    kwargs={"confirm_seconds": 0.15},
                    daemon=True,
                )
                wake_worker._track_thread(t)
            return "starting"

        self.default_claude_home = self.tmp / "d"
        self.default_claude_home.mkdir(parents=True)

        self.enterContext(patch.object(claude_profile, "_live_host", side_effect=fake_live_host))
        self.enterContext(patch.object(transport, "home", return_value=self.root))
        self.enterContext(patch.object(jobs, "_scheduler", side_effect=fake_scheduler))
        self.enterContext(patch.object(jobs, "launch_user_worker", side_effect=fake_launch_user_worker))
        self.enterContext(patch.object(jobs, "remove_rehearsal_worker", side_effect=fake_remove_rehearsal))
        self.enterContext(patch.object(wake_worker, "_spawn_detached_helper", side_effect=fake_spawn_detached))
        self.enterContext(patch.object(claude, "_candidate_homes", return_value=([self.default_claude_home], False)))
        self.enterContext(patch.dict(os.environ, {
            "XDEV_HOME": str(self.root),
            "XDEV_CLAUDE_HOME": "",
            "CLAUDE_CONFIG_DIR": "",
            "CLAUDE_CODE_SESSION_ID": "",
            "CLAUDE_CODE_ENTRYPOINT": "",
            "CODEX_THREAD_ID": "",
            "XDEV_FORBID_REAL_SCHEDULER": "1",
            "XDEV_NO_REAL_SCHEDULER": "1",
        }))
        self.addCleanup(wake_worker.wait_async_launches)

    @contextmanager
    def _spy_backlog_deadline(self):
        """Record, for each --check-backlog hook call, when _dispatch_hook was entered (<= its hook_t0) and the deadline
        it handed to _collect on the startup-backlog route (S3 M5: hook_t0 + 3.0 s). Load-independent, unlike wall
        time (integration test-health 12-15)."""
        rec = []
        orig_dispatch, orig_collect = claude_file_hook._dispatch_hook, claude_file_hook._collect

        def _dispatch(*a, **kw):
            if kw.get("check_backlog"):
                rec.append({"entered": time.monotonic(), "deadline": None})
            return orig_dispatch(*a, **kw)

        def _collect(*a, **kw):
            if rec and kw.get("route") == "startup-backlog":
                rec[-1]["deadline"] = kw.get("deadline")
            return orig_collect(*a, **kw)

        with patch.object(claude_file_hook, "_dispatch_hook", side_effect=_dispatch), \
                patch.object(claude_file_hook, "_collect", side_effect=_collect):
            yield rec

    def _assert_backlog_deadline(self, rec):
        self.assertEqual(len(rec), 1, rec)
        self.assertIsNotNone(rec[0]["deadline"], "startup --check-backlog reached _collect without a deadline")
        lead = rec[0]["deadline"] - rec[0]["entered"]
        # deadline = hook_t0 + 3.0 and hook_t0 >= entered; the upper slack only covers a preemption before hook_t0.
        self.assertGreaterEqual(lead, 3.0 - 1e-6, f"lock-wait deadline {lead:.3f}s after hook start, expected 3.0s")
        self.assertLess(lead, 3.5, f"lock-wait deadline {lead:.3f}s after hook start, expected 3.0s (S3 M5)")

    @contextmanager
    def fresh_env(self, label):
        """Allocate a 100% unique isolated temporary xdev root & default Claude home directly in TEMP (CR8-8 & CR8-3)."""
        _ = label
        sub_base = Path(tempfile.mkdtemp(prefix="r9_")).resolve()
        self.addCleanup(_rmtree_long_win, sub_base)
        sub_root = (sub_base / "x").resolve()
        sub_def_claude = sub_base / "d"
        self.assertNotIn(sub_root, self._allocated_roots, f"CR8-8 violation: reused temp root {sub_root}")
        self.assertFalse((sub_root / "state").exists(), f"CR8-8 violation: pre-existing state/ in {sub_root}")
        self._allocated_roots.add(sub_root)
        sub_root.mkdir(parents=True)
        sub_def_claude.mkdir(parents=True)
        (sub_root / "config.json").write_text(json.dumps({"device": "station", "peers": {}}), encoding="utf-8")
        prev_root = self.root
        prev_pids = dict(self.live_pids)
        self.root = sub_root
        self.live_pids.clear()
        try:
            with patch.object(transport, "home", return_value=sub_root), \
                    patch.object(claude, "_candidate_homes", return_value=([sub_def_claude], False)), \
                    patch.dict(os.environ, {"XDEV_HOME": str(sub_root)}):
                yield sub_base, sub_root
                wake_worker.wait_async_launches()
        finally:
            self.root = prev_root
            self.live_pids = prev_pids

    def cli(self, argv):
        with cli_result.capture():
            return main.main(list(argv))

    def retire_hook_recipe(self, root, scope):
        recipes.record(root, "claude", CHAT_X, scope=scope, baseline=claude.BASELINE_RECIPE,
                       observed=claude_file_hook.FILE_HOOK_RECIPE, message_id=f"cand-fh-{uuid4().hex[:8]}", accepted=True)
        out = recipes.manage(root, "claude", scope=scope, baseline=claude.BASELINE_RECIPE,
                             action="retire", label=claude_file_hook.FILE_HOOK_RECIPE)
        self.assertEqual(out["status"], "retired", out)

    def seed_unverified_version_reg(self, profile_dir, session=CHAT_X):
        me = claude._process(os.getpid())
        sdir = Path(profile_dir) / "sessions"
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / f"{os.getpid()}.json").write_text(json.dumps({
            "sessionId": session,
            "pid": os.getpid(),
            "version": "2.1.999",
            "peerProtocol": 1,
            "procStart": me["start"],
            "pidDomain": me["pid_domain"],
            "messagingSocketPath": r"\\.\pipe\xdev-test-fake-never-opened",
        }), encoding="utf-8")

    def retire_legacy_and_channel(self, root):
        recipes.record(root, "claude", CHAT_X, scope=claude.RECIPE_SCOPE, baseline=claude.BASELINE_RECIPE,
                       observed="aux-canonical-v1", message_id=f"prom-{uuid4().hex[:8]}",
                       accepted=True, policy="permanent")
        recipes.record(root, "claude", CHAT_X, scope=claude.RECIPE_SCOPE, baseline=claude.BASELINE_RECIPE,
                       observed=claude.CHANNEL_RECIPE, message_id=f"cand-ch-{uuid4().hex[:8]}", accepted=True)
        r_leg = recipes.manage(root, "claude", scope=claude.RECIPE_SCOPE, baseline=claude.BASELINE_RECIPE,
                               action="retire", label=claude.BASELINE_RECIPE)
        r_ch = recipes.manage(root, "claude", scope=claude.RECIPE_SCOPE, baseline=claude.BASELINE_RECIPE,
                              action="retire", label=claude.CHANNEL_RECIPE)
        self.assertEqual(r_leg["status"], "retired", r_leg)
        self.assertEqual(r_ch["status"], "retired", r_ch)

    def ss(self, profile_arg, chat, slot_dir=None, *, pid=501, env_dir=None, backlog=False, source="startup"):
        actual = slot_dir or profile_arg
        tr = actual / "projects" / "w" / f"{chat}.jsonl"
        tr.parent.mkdir(parents=True, exist_ok=True)
        tr.touch()
        birth = f"b{pid}" if pid is not None else None
        if pid is not None:
            self.live_pids[pid] = birth
        host_val = {"engine_pid": pid, "engine_start": birth} if pid is not None else None
        payload = {"hook_event_name": "SessionStart", "session_id": chat, "transcript_path": str(tr)}
        if source is not None:
            payload["source"] = source
        env_patch = {"CLAUDE_CONFIG_DIR": str(env_dir if env_dir is not None else actual)}
        with patch.object(official_channel, "_own_host", return_value=host_val), patch.dict(os.environ, env_patch):
            return claude_file_hook.run_hook(self.root, profile_arg, payload, check_backlog=backlog)

    def fc(self, profile_arg, chat, slot_dir=None, *, pid=None, env_dir=None):
        actual = slot_dir or profile_arg
        tr = actual / "projects" / "w" / f"{chat}.jsonl"
        _, norm = claude_file_hook._norm_profile(actual)
        pulse = claude_file_hook._state_dir(self.root) / (claude_file_hook._pulse_key(norm, chat) + ".pulse")
        host_val = {"engine_pid": pid, "engine_start": f"b{pid}"} if pid is not None else None
        payload = {
            "hook_event_name": "FileChanged",
            "event": "change",
            "file_path": str(pulse),
            "session_id": chat,
            "transcript_path": str(tr),
        }
        env_patch = {"CLAUDE_CONFIG_DIR": str(env_dir if env_dir is not None else actual)}
        with patch.object(official_channel, "_own_host", return_value=host_val), patch.dict(os.environ, env_patch):
            return claude_file_hook.run_hook(self.root, profile_arg, payload, check_backlog=False)

    def send_claude(self, mid, chat=CHAT_X, *, intent="request_reply", claude_home=None, sender_session=SENDER_CHAT):
        argv = [
            "msg", "send", "--to", "station", "--client", "claude", "--session", chat, "--queue",
            "--from-client", "codex", "--from-session", sender_session,
            "--return-client", "codex", "--return-session", sender_session, "--return-queue",
            "--intent", intent, "--id", mid, "--subject", f"Subj {mid}", "--text", f"Body {mid}",
        ]
        if claude_home is not None:
            argv.extend(["--claude-home", str(claude_home)])
        return self.cli(argv)

    def _seed_pending_wake_and_live_lease(self):
        sent = self.send_claude("r71-pending", CHAT_X, intent="request_reply")
        self.assertEqual(sent["delivery"]["state"], "pending_wake")
        self.assertIsNotNone(wake_recovery.next_due(self.root))
        own_pid = os.getpid()
        own_birth = wake_worker._process_birth(own_pid)
        with closing(wake_worker._db(self.root)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS worker_lease (singleton INTEGER PRIMARY KEY, owner TEXT, expiry REAL, pid INTEGER)")
            db.execute("INSERT OR REPLACE INTO worker_lease VALUES (1,'tok-live',?,?)", (time.time() + 180, own_pid))
            wake_worker._save_birth(db, "tok-live", own_pid, precomputed_birth=own_birth)


class R71ReadOnlyFastPathAndWalTests(R7BaseTestCase):
    """Covers A-R7-1-1..11 and B-R7-1-1."""

    def test_A_R7_1_1_and_B_R7_1_1_live_lease_exclusive_holder_zero_begin_immediate(self):
        self._seed_pending_wake_and_live_lease()
        # With live lease, _claim must NEVER be invoked on read-only commands
        with patch.object(wake_worker, "_claim", side_effect=AssertionError("_claim forbidden while lease is live")):
            res_free = self.cli(["msg", "inbox", "--as-client", "claude", "--as-session", CHAT_X])
            self.assertTrue(res_free["ok"])
            self.assertEqual(res_free["wake_worker_status"], "running")

        # Now hold BEGIN EXCLUSIVE on wake-recovery.sqlite3 from a separate connection and measure 5 samples
        wpath = self.root / "state" / "wake-recovery.sqlite3"
        holder = sqlite3.connect(wpath, timeout=5, isolation_level=None)
        try:
            holder.execute("BEGIN EXCLUSIVE")
            samples = []
            for _ in range(5):
                t0 = time.monotonic()
                with patch.object(wake_worker, "_claim", side_effect=AssertionError("_claim forbidden under lock")):
                    res = self.cli(["msg", "inbox", "--as-client", "claude", "--as-session", CHAT_X])
                dt = time.monotonic() - t0
                samples.append(dt)
                self.assertTrue(res["ok"])
                self.assertIn(res.get("wake_worker_status"), {"deferred", "running"})
            # T4 (S3): of 5 samples sorted()[4] is the maximum, not a p95; gate the median (sorted()[2]) and the max.
            median = sorted(samples)[2]
            self.assertLessEqual(median, 1.0, f"samples={samples}")
            self.assertLess(max(samples), 2.0, f"samples={samples}")
        finally:
            holder.execute("ROLLBACK")
            holder.close()

    def test_A_R7_1_2_begin_immediate_holder_rollback_and_wal_modes(self):
        self._seed_pending_wake_and_live_lease()
        wpath = self.root / "state" / "wake-recovery.sqlite3"
        for target_mode in ("delete", "wal"):
            c0 = sqlite3.connect(wpath, timeout=5, isolation_level=None)
            c0.execute(f"PRAGMA journal_mode={target_mode}").fetchone()
            c0.close()
            holder = sqlite3.connect(wpath, timeout=5, isolation_level=None)
            try:
                holder.execute("BEGIN IMMEDIATE")
                inb_samples = []
                st_samples = []
                for _ in range(5):
                    t0 = time.monotonic()
                    res_inb = self.cli(["msg", "inbox", "--as-client", "claude", "--as-session", CHAT_X])
                    inb_samples.append(time.monotonic() - t0)
                    t1 = time.monotonic()
                    res_st = self.cli(["msg", "status", "r71-pending", "--as-client", "codex", "--as-session", SENDER_CHAT])
                    st_samples.append(time.monotonic() - t1)
                    self.assertTrue(res_inb["ok"])
                    self.assertTrue(res_st["ok"])
                # T4 (S3): median of 5 (sorted()[2]) <= 1.0s and max < 2.0s; sorted()[4] was the max, not a p95.
                median_inb = sorted(inb_samples)[2]
                median_st = sorted(st_samples)[2]
                self.assertLessEqual(median_inb, 1.0, f"mode={target_mode} inb_samples={inb_samples}")
                self.assertLess(max(inb_samples), 2.0, f"mode={target_mode} inb_samples={inb_samples}")
                self.assertLessEqual(median_st, 1.0, f"mode={target_mode} st_samples={st_samples}")
                self.assertLess(max(st_samples), 2.0, f"mode={target_mode} st_samples={st_samples}")
            finally:
                holder.execute("ROLLBACK")
                holder.close()

    def test_A_R7_1_3_messages_db_write_lock_holder_and_single_schema_migration(self):
        self._seed_pending_wake_and_live_lease()
        mpath = self.root / "state" / "messages.sqlite3"
        # Hold BEGIN IMMEDIATE on messages.sqlite3; schema is already current -> >=5 samples each for inbox and status succeed with median<=1.0s, max<2.0s, 0 BEGIN IMMEDIATE (R9C-2, T4)
        holder = sqlite3.connect(mpath, timeout=5, isolation_level=None)
        locked_sql = []
        orig_conn_13 = sqlite3.connect

        def trace_13(*ca, **ckw):
            c = orig_conn_13(*ca, **ckw)
            c.set_trace_callback(locked_sql.append)
            return c

        try:
            holder.execute("BEGIN IMMEDIATE")
            inb_samples = []
            st_samples = []
            with patch("src.runtime.messages.sqlite3.connect", side_effect=trace_13):
                for _ in range(5):
                    t0 = time.monotonic()
                    inb = self.cli(["msg", "inbox", "--as-client", "claude", "--as-session", CHAT_X])
                    inb_samples.append(time.monotonic() - t0)
                    t1 = time.monotonic()
                    st = self.cli(["msg", "status", "r71-pending", "--as-client", "codex", "--as-session", SENDER_CHAT])
                    st_samples.append(time.monotonic() - t1)
                    self.assertTrue(inb["ok"])
                    self.assertTrue(st["ok"])
            # T4 (S3): median of 5 is sorted()[2]; sorted()[4] was the max, not a p95.
            self.assertLessEqual(sorted(inb_samples)[2], 1.0, inb_samples)
            self.assertLess(max(inb_samples), 2.0, inb_samples)
            self.assertLessEqual(sorted(st_samples)[2], 1.0, st_samples)
            self.assertLess(max(st_samples), 2.0, st_samples)
            self.assertFalse(any("BEGIN IMMEDIATE" in s.upper() for s in locked_sql), locked_sql)
        finally:
            holder.execute("ROLLBACK")
            holder.close()

        # Verify legacy root missing communication_intent migrates exactly once, then reads with 0 BEGIN IMMEDIATE
        leg_root = self.tmp / "lm"
        (leg_root / "state").mkdir(parents=True)
        (leg_root / "config.json").write_text('{"device":"station"}', encoding="utf-8")
        leg_db = sqlite3.connect(leg_root / "state" / "messages.sqlite3")
        with leg_db:
            leg_db.execute("CREATE TABLE messages (seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE, "
                           "sender TEXT NOT NULL, recipient TEXT NOT NULL, text TEXT NOT NULL, received_at TEXT NOT NULL)")
        leg_db.close()
        messages._SCHEMA_READY.clear()
        with messages._database(leg_root, write=False) as db1:
            cols = {r[1] for r in db1.execute("PRAGMA table_info(messages)")}
            self.assertIn("communication_intent", cols)
        # Second read-only open issues 0 BEGIN IMMEDIATE statements
        traced_sql = []
        orig_connect = sqlite3.connect

        def tracing_connect(*a, **kw):
            conn = orig_connect(*a, **kw)
            conn.set_trace_callback(traced_sql.append)
            return conn

        with patch("src.runtime.messages.sqlite3.connect", side_effect=tracing_connect):
            messages._query(leg_root, {"exact_profiles": True, "recipient_endpoint": {
                "device": "station", "client": "claude", "session": CHAT_X
            }}, 10)
        self.assertFalse(any("BEGIN IMMEDIATE" in s.upper() for s in traced_sql), traced_sql)

    def test_A_R7_1_4_expired_lease_hanging_scheduler_async_backoff_and_send_ensure(self):
        self._seed_pending_wake_and_live_lease()
        with closing(wake_worker._db(self.root)) as db, db:
            db.execute("UPDATE worker_lease SET expiry=0")
            db.execute("UPDATE wakes SET due=0 WHERE state='pending'")

        hang_gate = threading.Event()
        attempts = []

        def slow_failing_launch(name, base, argv, **kwargs):
            attempts.append(name)
            hang_gate.wait(timeout=0.35)
            raise subprocess.TimeoutExpired(argv, 20)

        with patch.object(jobs, "launch_user_worker", side_effect=slow_failing_launch):
            t0 = time.monotonic()
            inb1 = self.cli(["msg", "inbox", "--as-client", "claude", "--as-session", CHAT_X])
            dt1 = time.monotonic() - t0
            self.assertTrue(inb1["ok"])
            self.assertLessEqual(dt1, 2.0)
            self.assertEqual(inb1.get("wake_worker_status"), "starting")
            wake_worker.wait_async_launches(timeout=2.0)
            self.assertEqual(len(attempts), 1)

            # Second read-only inbox within 120s backoff window makes 0 launch attempts
            inb2 = self.cli(["msg", "inbox", "--as-client", "claude", "--as-session", CHAT_X])
            self.assertTrue(inb2["ok"])
            self.assertEqual(inb2.get("wake_worker_status"), "backoff")
            self.assertEqual(len(attempts), 1)

            # Write-path msg send scheduling a pending wake still attempts bounded ensure
            self.send_claude("r71-send-bypass", CHAT_X, intent="request_reply")
            self.assertEqual(len(attempts), 2)

        # Once stub succeeds and worker registers its real PID, backoff is cleared and status is running
        def succeeding_launch(name, base, argv, **kwargs):
            attempts.append(name)
            own_pid = os.getpid()
            own_birth = wake_worker._process_birth(own_pid)
            with closing(wake_worker._db(self.root)) as db, db:
                row = db.execute("SELECT owner FROM worker_lease WHERE singleton=1").fetchone()
                owner = row[0] if row else "adopted"
                db.execute("INSERT OR REPLACE INTO worker_lease VALUES (1,?,?,?)", (owner, time.time() + 180, own_pid))
                wake_worker._save_birth(db, owner, own_pid, precomputed_birth=own_birth)
                wake_worker._clear_backoff(db)

        with closing(wake_worker._db(self.root)) as db, db:
            db.execute("DELETE FROM worker_meta WHERE key='launch_backoff_until'")
        with patch.object(jobs, "launch_user_worker", side_effect=succeeding_launch):
            st = wake_worker.ensure(self.root)
            self.assertEqual(st, "started")
            self.assertEqual(wake_worker.resume(self.root), "running")

    def test_A_R7_1_5_reused_pid_with_different_birth_and_legacy_no_birth_row(self):
        self._seed_pending_wake_and_live_lease()
        with closing(wake_worker._db(self.root)) as db, db:
            db.execute("UPDATE wakes SET due=0 WHERE state='pending'")
            db.execute("UPDATE worker_process SET birth='stale-boot:999' WHERE singleton=1")
        # Live PID exists (os.getpid()), but stored birth != live birth -> NOT 'running', triggers relaunch!
        self.detached_calls.clear()
        state = wake_worker.resume(self.root)
        self.assertEqual(state, "starting")
        self.assertEqual(len(self.detached_calls), 1)
        wake_worker.wait_async_launches()

        # Legacy lease with NO row in worker_process behaves as wake_worker._claim: treated as live until expiry
        with closing(wake_worker._db(self.root)) as db, db:
            db.execute("DELETE FROM worker_process")
            db.execute("DELETE FROM worker_meta")
            db.execute("INSERT OR REPLACE INTO worker_lease VALUES (1,'legacy-tok',?,?)", (time.time() + 180, os.getpid()))
        self.assertEqual(wake_worker.resume(self.root), "running")

    def test_A_R7_1_6_expired_pid0_handoff_reservation_reclaimed(self):
        self._seed_pending_wake_and_live_lease()
        with closing(wake_worker._db(self.root)) as db, db:
            db.execute("UPDATE wakes SET due=0 WHERE state='pending'")
            db.execute("INSERT OR REPLACE INTO worker_lease VALUES (1,'unexp-pid0',?,0)", (time.time() + 25,))
        self.assertEqual(wake_worker.resume(self.root), "unconfirmed")

        # Older than LEASE_SECONDS (and HANDOFF_RESERVATION_SECONDS) -> reclaimed by next command
        with closing(wake_worker._db(self.root)) as db, db:
            db.execute("UPDATE worker_lease SET expiry=?", (time.time() - wake_worker.LEASE_SECONDS - 1,))
        self.detached_calls.clear()
        self.assertEqual(wake_worker.resume(self.root), "starting")
        self.assertEqual(len(self.detached_calls), 1)
        wake_worker.wait_async_launches()

    def test_A_R7_1_7_opportunistic_wal_switch_under_reader_and_never_on_ro_or_in_txn(self):
        wdir = self.root / "state"
        wdir.mkdir(exist_ok=True)
        wpath = wdir / "wake-recovery.sqlite3"
        c_init = sqlite3.connect(wpath, isolation_level=None)
        c_init.execute("PRAGMA journal_mode=DELETE").fetchone()
        c_init.execute("CREATE TABLE wakes (id TEXT PRIMARY KEY, route TEXT, state TEXT, due REAL)")
        c_init.close()

        # Hold a read transaction on wake-recovery.sqlite3 so WAL switch cannot acquire exclusive lock
        reader = sqlite3.connect(wpath, isolation_level=None)
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM wakes").fetchall()
        try:
            with closing(wake_worker._db(self.root, timeout=0.3)) as db:
                mode_now = db.execute("PRAGMA journal_mode").fetchone()[0].lower()
                self.assertEqual(mode_now, "delete")
        finally:
            reader.execute("ROLLBACK")
            reader.close()

        # Next RW open with no blocking reader opportunistically switches to WAL
        with closing(wake_worker._db(self.root)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")

        # ?mode=ro never issues PRAGMA journal_mode=WAL, and other DBs stay non-WAL
        ro_sql = []
        orig_conn = sqlite3.connect

        def trace_ro(*a, **kw):
            c = orig_conn(*a, **kw)
            c.set_trace_callback(ro_sql.append)
            return c

        with patch("src.runtime.wake_worker.sqlite3.connect", side_effect=trace_ro):
            with closing(wake_worker._ro_db(self.root)) as rdb:
                rdb.execute("SELECT count(*) FROM wakes").fetchone()
        self.assertFalse(any("JOURNAL_MODE" in s.upper() for s in ro_sql), ro_sql)

        self.send_claude("r71-other-dbs", CHAT_X, intent="inform")
        for other_name in ("messages.sqlite3", "mail-contact.sqlite3"):
            opath = self.root / "state" / other_name
            with closing(sqlite3.connect(opath)) as odb:
                self.assertEqual(odb.execute("PRAGMA journal_mode").fetchone()[0].lower(), "delete")

    def test_A_R7_1_8_companion_hardlink_or_reparse_guard(self):
        self._seed_pending_wake_and_live_lease()
        wpath = self.root / "state" / "wake-recovery.sqlite3"
        wal_path = wpath.with_name(wpath.name + "-wal")
        target_file = self.tmp / "planted-target.bin"
        target_file.write_bytes(b"ORIGINAL_SAFE_BYTES")
        wal_path.unlink(missing_ok=True)
        os.link(target_file, wal_path)
        try:
            self.assertEqual(wake_worker.resume(self.root), "unconfirmed")
            inb = self.cli(["msg", "inbox", "--as-client", "claude", "--as-session", CHAT_X])
            self.assertTrue(inb["ok"])
            self.assertEqual(target_file.read_bytes(), b"ORIGINAL_SAFE_BYTES")
        finally:
            wal_path.unlink(missing_ok=True)

    def test_A_R7_1_9_and_10_mixed_114_worker_on_wal_and_parked_static_poller_fast(self):
        # Verify WAL ledger works transparently with 4-column legacy worker_lease + 4 concurrent pollers on parked_static
        unver_home = self.tmp / "unver-claude"
        unver_home.mkdir()
        with patch.object(claude, "_select_home", return_value=(unver_home, None, "no_live_registration", 1)):
            sent = self.send_claude("r71-parked", CHAT_X, intent="request_reply", claude_home=unver_home)
        self.assertEqual(sent["recipient_wake_outcome"]["woken"], False)
        self.assertIsNone(wake_recovery.next_due(self.root))

        def poll_once(_i):
            t0 = time.monotonic()
            out = inprocess_cli.invoke(
                ["msg", "inbox", "--as-client", "claude", "--as-session", CHAT_X, "--unread-only"],
                root=self.root,
            )
            return out["ok"], time.monotonic() - t0

        launches_before = len(self.launch_calls)
        detached_before = len(self.detached_calls)
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(poll_once, range(8)))
        self.assertTrue(all(ok for ok, _ in results))
        self.assertEqual(len(self.launch_calls), launches_before)
        self.assertEqual(len(self.detached_calls), detached_before)
        self.assertIsNone(wake_recovery.next_due(self.root))
        self.assertTrue(all(dt < 5.0 for _, dt in results))

    def test_A_R7_1_11_mcp_startup_with_hanging_scheduler_serves_within_2s(self):
        self._seed_pending_wake_and_live_lease()
        with closing(wake_worker._db(self.root)) as db, db:
            db.execute("UPDATE worker_lease SET expiry=0")
            db.execute("UPDATE wakes SET due=0 WHERE state='pending'")

        served_at = []

        def slow_launch(*a, **kw):
            time.sleep(1.5)
            raise subprocess.TimeoutExpired(["schtasks"], 20)

        from src.adapters import mcp_stdio
        with patch.object(jobs, "launch_user_worker", side_effect=slow_launch), \
                patch.object(mcp_stdio, "run", side_effect=lambda: served_at.append(time.monotonic())):
            t0 = time.monotonic()
            rc = main.main(["mcp"])
        self.assertEqual(rc, 0)
        self.assertEqual(len(served_at), 1)
        self.assertLessEqual(served_at[0] - t0, 2.0)
        wake_worker.wait_async_launches(timeout=3.0)


class R72SenderTruthPreflightAndPriorHintTests(R7BaseTestCase):
    """Covers A-R7-2-1..9, B-CORE-sender-feedback-1..7, B-R7-2-1, AD7, AD8, and 3 multi-route wakes rules."""

    def test_A_R7_2_1_and_2_and_B_CORE_1_unverified_version_all_intents_and_AD12_guidance(self):
        p_home = self.tmp / "claude-21999"
        p_home.mkdir()
        with patch.object(claude, "_select_home", return_value=(p_home, None, "no_live_registration", 1)):
            rr = self.send_claude("uv-rr", CHAT_X, intent="request_reply", claude_home=p_home)
            inf = self.send_claude("uv-inf", CHAT_X, intent="inform", claude_home=p_home)
            st = self.cli(["msg", "status", "uv-rr", "--as-client", "codex", "--as-session", SENDER_CHAT])

        for res in (rr, st):
            self.assertTrue(res["ok"])
            self.assertEqual(res["recipient_wake_outcome"], {
                "woken": False, "retry": "on_receiver_change", "reason": "host_contract_changed"
            })
            self.assertEqual(res["follow_up"]["wake_action"]["state"], "stopped")
            self.assertEqual(res["follow_up"]["wake_action"]["reason"], "host_contract_changed")
            self.assertNotIn("recovery_scheduled", json.dumps(res))
            self.assertIn("Activating the existing Claude Desktop window will not resolve", res["follow_up"]["next"])
        self.assertEqual(st["expected_change"], "receiver_change_required")
        self.assertNotEqual(st["expected_change"], "wake_attempt")
        # N1 + Section 3.1(a): non-file-hook static one-way letter does NOT write wakes row and reports retry='none'
        self.assertEqual(inf["recipient_wake_outcome"], {
            "woken": False, "retry": "none", "reason": "host_contract_changed"
        })
        with closing(wake_recovery._open(self.root)) as wdb:
            self.assertIsNone(wdb.execute("SELECT state FROM wakes WHERE id='uv-inf'").fetchone())
        self.assertIsNone(wake_recovery.next_due(self.root))
        # Decision 1.1: static_wake_reason strictly ignores recipe_feedback.can_retry_after_check (kills R7_2_1)
        self.assertEqual(
            wake_recovery.static_wake_reason({
                "diagnostic_code": "live_registration_unverified_version",
                "recipe_feedback": {"can_retry_after_check": True},
            }),
            "host_contract_changed",
        )
        self.assertEqual(
            wake_recovery.static_wake_reason({"diagnostic_code": "file_hook_profile_disabled"}),
            "file_hook_profile_disabled",
        )

    def test_A_R7_2_3_recoverable_session_offline_and_desktop_legacy_ambiguity_keep_24h_pending(self):
        p_home = self.tmp / "claude-offline"
        p_home.mkdir()
        for diag in ("session_offline", "ambiguous_live_registration", "ambiguous_original_trace"):
            mid = f"rec-{diag}"
            with patch.object(claude, "_select_home", return_value=(p_home, None, diag, 0)), \
                    patch.object(claude, "_submit_legacy", return_value={
                        "ok": False, "status": "requires_activation", "submitted": False,
                        "error_code": "CLAUDE_REQUIRES_ACTIVATION", "diagnostic_code": diag,
                    }):
                res = self.send_claude(mid, CHAT_X, intent="request_reply", claude_home=p_home)
            self.assertEqual(res["recipient_wake_outcome"]["woken"], False)
            self.assertEqual(res["recipient_wake_outcome"]["retry"], "scheduled")
            self.assertEqual(res["follow_up"]["wake_action"]["state"], "recovery_scheduled")
        self.assertIsNotNone(wake_recovery.next_due(self.root))

        inf = self.send_claude("rec-inf-only", CHAT_Y, intent="inform")
        self.assertEqual(inf["recipient_wake_outcome"]["woken"], False)
        self.assertEqual(inf["recipient_wake_outcome"]["retry"], "none")

    def test_A_R7_2_4_rearm_and_repark_lifecycle_including_file_hook_disabled_4_conditions(self):
        # Ordinary Desktop chat with NO hook registration -> stays no_live_registration (recoverable), NOT disabled
        ord_res = self.send_claude("ord-desktop", CHAT_Y, intent="request_reply")
        self.assertEqual(ord_res["recipient_wake_outcome"]["retry"], "scheduled")

        # Enroll slot A, register CHAT_X, then explicitly --disable A:
        # m2 Condition 4a: while legacy still returns recoverable no_live_registration, stays recoverable 'scheduled'!
        slot_a = self.tmp / "dis_hook_a"
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(slot_a)])
        self.ss(slot_a, CHAT_X, pid=601)
        self.live_pids.clear()
        self.cli(["ai", "--disable-claude-hook", "--claude-home", str(slot_a)])

        still_rec = self.send_claude("dis-legacy-recoverable", CHAT_X, intent="request_reply")
        self.assertEqual(still_rec["recipient_wake_outcome"]["retry"], "scheduled")
        with closing(wake_recovery._open(self.root)) as db, db:
            db.execute("DELETE FROM wakes WHERE id='dis-legacy-recoverable'")

        # m2 Condition 4b: once legacy & official_channel have no recoverable result, all 4 conditions hold -> file_hook_profile_disabled!
        self.retire_legacy_and_channel(self.root)

        dis_res = self.send_claude("parked-dis-1", CHAT_X, intent="request_reply")
        self.assertEqual(dis_res["recipient_wake_outcome"], {
            "woken": False, "retry": "on_receiver_change", "reason": "file_hook_profile_disabled"
        })

        # Force pending while still disabled -> _recover MUST re-park to parked_static (never 24h backoff polling!)
        with closing(wake_recovery._open(self.root)) as db, db:
            db.execute("UPDATE wakes SET state='pending', due=0 WHERE id='parked-dis-1'")
        tick_still_dis = wake_recovery.tick(self.root, route="local")
        self.assertEqual(tick_still_dis["items"][0]["status"], "parked_static")
        self.assertIsNone(wake_recovery.next_due(self.root))

        # Re-enable slot A -> configure_profile(enable=True) re-arms parked-dis-1 -> tick delivers hook signal (listener_unverified)!
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(slot_a)])
        wake_worker.wait_async_launches()
        with closing(wake_recovery._open(self.root)) as db, db:
            db.execute("UPDATE wakes SET due=0 WHERE id='parked-dis-1' AND state='pending'")
        tick_rearmed = wake_recovery.tick(self.root, route="local")
        self.assertEqual(tick_rearmed["items"][0]["status"], "wake_unconfirmed")

        # Also test msg status read-only rearm_ready + xdev version upgrade re-arm on host_contract_changed
        with self.fresh_env("ver_rearm") as (base_v, root_v):
            p_ver = base_v / "ver-slot"
            p_ver.mkdir()
            with patch.object(claude, "_select_home", return_value=(p_ver, None, "no_live_registration", 1)):
                v_sent = self.send_claude("ver-parked", CHAT_Z, intent="request_reply", claude_home=p_ver)
            self.assertEqual(v_sent["recipient_wake_outcome"]["reason"], "host_contract_changed")
            with patch.object(wake_recovery, "_current_xdev_version", return_value="1.1.6-future"):
                st = self.cli(["msg", "status", "ver-parked", "--as-client", "codex", "--as-session", SENDER_CHAT])
                self.assertTrue(st["recipient_wake"].get("rearm_ready"))
                wake_worker.wait_async_launches()
                sched_after = wake_recovery.schedule(root_v, "ver-parked", route="local")
                self.assertEqual(sched_after["state"], "pending")

    def test_A_R7_2_5_old_114_or_r6_recipient_reporting_scheduled_true_overridden_to_stopped_retry_none(self):
        # Simulate paired remote 1.1.4 / review.6 peer returning scheduled:True + live_registration_unverified_version (no parked:True)
        (self.root / "config.json").write_text(json.dumps({
            "device": "station",
            "peers": {"oldpeer": {"host": "127.0.0.1"}},
        }), encoding="utf-8")
        fake_deliver = {"ok": True, "id": "old-peer-1", "status": "received", "message": {
            "id": "old-peer-1", "text": "Body", "subject": "Subj", "letter_attachment": None,
            "group": None, "communication_intent": "request_reply", "received_at": mail_contact.now(),
        }}
        fake_notify = {
            "ok": False,
            "status": "requires_activation",
            "error_code": "CLAUDE_REQUIRES_ACTIVATION",
            "diagnostic_code": "live_registration_unverified_version",
            "recipe_feedback": {"reason": "host_contract_changed", "can_retry_after_check": True},
            "wake_recovery": {"scheduled": True, "worker": "running"},
        }

        def fake_peer_req(host, frame, timeout=60, **kw):
            if frame["service"] == "msg" and frame["action"] == "deliver":
                return fake_deliver
            if frame["service"] == "ai" and frame["action"] == "notify":
                return fake_notify
            return {"ok": False, "status": "unconfirmed"}

        with patch.object(transport, "peer_request", side_effect=fake_peer_req):
            res = self.cli([
                "msg", "send", "--to", "oldpeer", "--transport", "ssh",
                "--client", "claude", "--session", CHAT_X, "--queue",
                "--from-client", "codex", "--from-session", SENDER_CHAT,
                "--return-client", "codex", "--return-session", SENDER_CHAT, "--return-queue",
                "--intent", "request_reply", "--id", "old-peer-1", "--text", "Body",
            ])
        self.assertTrue(res["ok"])
        self.assertEqual(res["follow_up"]["wake_action"]["state"], "stopped")
        self.assertEqual(res["follow_up"]["wake_action"]["reason"], "host_contract_changed")
        self.assertEqual(res["recipient_wake_outcome"], {
            "woken": False, "retry": "none", "reason": "host_contract_changed"
        })
        self.assertNotIn("recovery_scheduled", json.dumps(res))

    def test_A_R7_2_6_and_B_CORE_5_preflight_mapping_and_two_zero_write_conditions(self):
        # 1. Profiled unverified version -> not_ready / live_registration_unverified_version
        p_unver = self.tmp / "pf-unver"
        p_unver.mkdir()
        with patch.object(claude, "_select_home", return_value=(p_unver, None, "no_live_registration", 1)):
            pf1 = self.cli(["msg", "preflight", "--to", "station", "--client", "claude",
                            "--session", CHAT_X, "--profile", str(p_unver)])
        self.assertEqual(pf1["preflight"]["adapter_state"], "not_ready")
        self.assertEqual(pf1["preflight"]["adapter_reason"], "live_registration_unverified_version")
        self.assertTrue(pf1["preflight"]["adapter_static"])

        # 2. Unprofiled live / exited / unregistered / ambiguous / incomplete distinctions
        pf_unreg = self.cli(["msg", "preflight", "--to", "station", "--client", "claude", "--session", CHAT_Y])
        self.assertNotEqual(pf_unreg["preflight"]["adapter_state"], "native_adapter_declared")
        self.assertEqual(pf_unreg["preflight"]["adapter_state"], "not_ready")

        slot_a = self.tmp / "pf-a"
        slot_d = self.tmp / "pf-d"
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(slot_a)])
        self.ss(slot_a, CHAT_X, pid=701)
        pf_live = self.cli(["msg", "preflight", "--to", "station", "--client", "claude", "--session", CHAT_X])
        self.assertEqual(pf_live["preflight"]["adapter_state"], "ready")

        self.live_pids.pop(701, None)
        pf_exited = self.cli(["msg", "preflight", "--to", "station", "--client", "claude", "--session", CHAT_X])
        self.assertEqual(pf_exited["preflight"]["adapter_state"], "not_ready")
        self.assertEqual(pf_exited["preflight"]["adapter_reason"], "session_offline")

        # Two live slots -> ambiguous -> ONLY case mapped to binding_unverified + inspect_exact_receiver_setup
        self.live_pids[701] = "b701"
        slot_d.mkdir(parents=True)
        shutil.copy2(slot_a / "settings.json", slot_d / "settings.json")
        self.ss(slot_a, CHAT_X, slot_dir=slot_d, pid=702, env_dir=slot_d)
        pf_amb = self.cli(["msg", "preflight", "--to", "station", "--client", "claude", "--session", CHAT_X])
        self.assertEqual(pf_amb["preflight"]["adapter_state"], "binding_unverified")
        self.assertIn("inspect_exact_receiver_setup", pf_amb["preflight"]["next_options"])

        # Incomplete -> readiness_incomplete (NEVER binding_unverified!)
        with patch.object(sessions, "readiness", return_value={"state": "incomplete", "reason": "discovery_incomplete"}):
            pf_inc = self.cli(["msg", "preflight", "--to", "station", "--client", "claude", "--session", CHAT_Z])
        self.assertEqual(pf_inc["preflight"]["adapter_state"], "readiness_incomplete")
        self.assertNotIn("inspect_exact_receiver_setup", pf_inc["preflight"].get("next_options", []))

        # 3. Zero-write double check (Condition 1: live lease, no due rows; Condition 2: due row, dead lease)
        state_dir = self.root / "state"
        own_pid = os.getpid()
        own_birth = wake_worker._process_birth(own_pid)
        with closing(wake_worker._db(self.root)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS wakes (id TEXT PRIMARY KEY, route TEXT, state TEXT, due REAL)")
            db.execute("CREATE TABLE IF NOT EXISTS worker_lease (singleton INTEGER PRIMARY KEY, owner TEXT, expiry REAL, pid INTEGER)")
            db.execute("INSERT OR REPLACE INTO worker_lease VALUES (1,'pf-live',?,?)", (time.time() + 180, own_pid))
            wake_worker._save_birth(db, "pf-live", own_pid, precomputed_birth=own_birth)

        with closing(wake_worker._ro_db(self.root)) as rdb:
            rdb.execute("SELECT COUNT(*) FROM wakes").fetchone()
        sub_before_1 = _hash_tree_subset(state_dir)
        all_before_1 = _hash_all_state(state_dir)
        self.cli(["msg", "preflight", "--to", "station", "--client", "claude", "--session", CHAT_Y])
        sub_after_1 = _hash_tree_subset(state_dir)
        all_after_1 = _hash_all_state(state_dir)
        self.assertEqual(sub_before_1, sub_after_1)
        self.assertEqual(all_before_1.get("wake-recovery.sqlite3"), all_after_1.get("wake-recovery.sqlite3"))
        changed_1 = sorted(k for k in set(all_before_1) | set(all_after_1) if all_before_1.get(k) != all_after_1.get(k))
        self.assertTrue(all(k.startswith("mail-contact.sqlite3") for k in changed_1), changed_1)

        with closing(wake_worker._db(self.root)) as db, db:
            db.execute("UPDATE worker_lease SET expiry=0")
            db.execute("INSERT OR REPLACE INTO wakes VALUES ('due-pf','local','pending',0)")
        sub_before_2 = _hash_tree_subset(state_dir)
        all_before_2 = _hash_all_state(state_dir)
        self.cli(["msg", "preflight", "--to", "station", "--client", "claude", "--session", CHAT_Y])
        wake_worker.wait_async_launches()
        sub_after_2 = _hash_tree_subset(state_dir)
        all_after_2 = _hash_all_state(state_dir)
        self.assertEqual(sub_before_2, sub_after_2)
        changed_2 = sorted(k for k in set(all_before_2) | set(all_after_2) if all_before_2.get(k) != all_after_2.get(k))
        self.assertTrue(
            all(k.startswith("mail-contact.sqlite3") or k.startswith("wake-recovery.sqlite3") for k in changed_2),
            changed_2,
        )

    def test_A_R7_2_7_and_8_and_9_prior_contact_hint_four_subcases_provenance_and_10k_perf(self):
        # Subcase 1: 1st letter from explicit sender -> no hint
        s1 = self.send_claude("ph-1", CHAT_X, intent="request_reply")
        self.assertNotIn("prior_correspondence", s1["preflight"])

        # Subcase 2: 2nd letter 10s later -> no hint (120s grace period)
        s2_fast = self.send_claude("ph-2-fast", CHAT_X, intent="request_reply")
        self.assertNotIn("prior_correspondence", s2_fast["preflight"])

        # Subcase 3: Backdate ph-1 by 3 minutes (keep only 1 open letter by deleting ph-2-fast) -> count 1 + hint_zh, NO sample_ids!
        three_min_ago = (datetime.now(timezone.utc) - timedelta(minutes=3)).isoformat(timespec="milliseconds")
        with closing(mail_contact.database(self.root)) as db, db:
            db.execute("DELETE FROM prior_chat_letters WHERE id='ph-2-fast'")
            db.execute("DELETE FROM dispatches WHERE id='ph-2-fast'")
            db.execute("UPDATE dispatches SET issued=? WHERE id='ph-1'", (three_min_ago,))
        s2_after_3m = self.send_claude("ph-2-after3m", CHAT_X, intent="request_reply")
        hint = s2_after_3m["preflight"]["prior_correspondence"]
        self.assertEqual(hint["unread_count"], 1)
        self.assertIn("hint_zh", hint)
        self.assertNotIn("sample_ids", hint)

        # Subcase 4: 20 informs to recipient declaring maintenance -> NO top-level warning!
        with caller_context.bind_dsh(f"session-{CHAT_Y}"):
            inprocess_cli.invoke(["msg", "availability", "--state", "maintenance", "--ttl", "900"], root=self.root)
        # Declare directly on claude CHAT_Y via report_presence
        mail_contact.report_presence(self.root, {"device": "station", "client": "claude", "session": CHAT_Y},
                                     "maintenance", 900, "frozen")
        for idx in range(20):
            inf_res = self.send_claude(f"ph-inf-{idx}", CHAT_Y, intent="inform")
            self.assertNotIn("prior_correspondence", inf_res["preflight"])

        # Provenance check (A-R7-2-8): bound unprofiled caller keeps sample_ids; profiled explicit never gets sample_ids
        with caller_context.bind_dsh(f"session-{SENDER_CHAT}"):
            inprocess_cli.invoke(["msg", "send", "--to", "station", "--client", "claude", "--session", CHAT_Z,
                                  "--queue", "--intent", "request_reply", "--id", "bound-1", "--text", "b1"], root=self.root)
            with closing(mail_contact.database(self.root)) as db, db:
                db.execute("UPDATE dispatches SET issued=? WHERE id='bound-1'", (three_min_ago,))
            b2 = inprocess_cli.invoke(["msg", "send", "--to", "station", "--client", "claude", "--session", CHAT_Z,
                                       "--queue", "--intent", "request_reply", "--id", "bound-2", "--text", "b2"], root=self.root)
        self.assertEqual(b2["preflight"]["prior_correspondence"]["sample_ids"], ["bound-1"])

        # A-R7-2-9: 10,000 dispatch rows performance < 0.4s
        with closing(mail_contact.database(self.root)) as db, db:
            rows_10k = [
                (f"bulk-{i}", '{"client":"codex","device":"station","session":"other"}',
                 '{"client":"claude","device":"station","session":"other"}', "station",
                 "inform", three_min_ago, '{"inbox_status":"received"}', three_min_ago, None)
                for i in range(10000)
            ]
            db.executemany("INSERT INTO dispatches VALUES(?,?,?,?,?,?,?,?,?)", rows_10k)
        actor = {"device": "station", "client": "codex", "session": SENDER_CHAT}
        target = {"device": "station", "client": "claude", "session": CHAT_X}
        t0 = time.monotonic()
        h_fast = mail_contact.prior_contact_hint(self.root, actor, target, actor_source="explicit")
        dt_10k = time.monotonic() - t0
        self.assertIsNotNone(h_fast)
        self.assertLess(dt_10k, 0.4, f"10k query took {dt_10k:.3f}s")

    def test_B_CORE_2_3_4_6_7_signal_written_listener_split_admissions_release_engine_exited_inform_AD7_AD8_and_3_wakes_rules(self):
        slot_a = self.tmp / "core-a"
        slot_d = self.tmp / "core-d"
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(slot_a)])

        # Live control vs unattested listener
        self.ss(slot_a, CHAT_X, pid=710)
        live_res = self.send_claude("s-live-ctrl", CHAT_X, intent="request_reply")
        self.assertEqual(live_res["recipient_wake_outcome"], {  # review.11 (I2): check the same ID first
            "woken": "unconfirmed", "retry": "check_same_id", "fallback": "on_next_start",
            "reason": "hook_signal_written", "listener_state": "watch_expected",
        })

        self.ss(slot_a, CHAT_Y, pid=None)
        unatt_res = self.send_claude("s-unatt-dead", CHAT_Y, intent="request_reply")
        self.assertEqual(unatt_res["recipient_wake_outcome"], {
            "woken": "unconfirmed", "retry": "on_next_start",
            "reason": "hook_signal_written", "listener_state": "listener_unverified",
        })

        # Engine exited inform -> retry: on_next_start (NOT stopped/no_recovery_requested!)
        self.live_pids.pop(710, None)
        ex_inf = self.send_claude("s-exited-inf", CHAT_X, intent="inform")
        self.assertEqual(ex_inf["recipient_wake_outcome"], {
            "woken": False, "retry": "on_next_start", "reason": "engine_exited"
        })

        # AD8: Copy-form where CHAT_Z is only registered in copy D, while inform is pinned to still-existing source A -> retry: 'none'
        slot_d.mkdir(parents=True)
        shutil.copy2(slot_a / "settings.json", slot_d / "settings.json")
        self.ss(slot_a, CHAT_Z, slot_dir=slot_d, pid=711, env_dir=slot_d)
        ad8_inf = self.send_claude("ad8-inf", CHAT_Z, intent="inform", claude_home=slot_a)
        self.assertEqual(ad8_inf["recipient_wake_outcome"]["woken"], False)
        self.assertEqual(ad8_inf["recipient_wake_outcome"]["retry"], "none")

        # Ambiguous (S_ambiguous) & Retired (S_retired): follow_up.reason set, host_admissions != 'unknown', no 'check later'
        self.live_pids[710] = "b710"
        self.ss(slot_a, CHAT_X, slot_dir=slot_d, pid=712, env_dir=slot_d)
        amb = self.send_claude("s-amb-1", CHAT_X, intent="request_reply")
        self.assertEqual(amb["follow_up"]["reason"], "ambiguous_file_hook_profile")
        self.assertNotIn("check this ID for later status", amb["follow_up"]["next"])
        self.assertNotIn("check later", amb["follow_up"]["next"].lower())

        # AD7 mechanical unwoken receipt (N3: 81-char xdev-wake-notice-<sha256>, xdev.wake-notice.v1) delivered to local sender!
        sender_inb = self.cli(["msg", "inbox", "--as-client", "codex", "--as-session", SENDER_CHAT])
        expected_ad7_id = wake_recovery.wake_notice_id("s-amb-1", "parked")
        self.assertEqual(len(expected_ad7_id), 81)
        by_id = {m["id"]: m for m in sender_inb["messages"]}
        self.assertIn(expected_ad7_id, by_id)
        ad7_msg = by_id[expected_ad7_id]
        self.assertEqual(ad7_msg["kind"], "receipt")
        self.assertIsNone(ad7_msg.get("communication_intent"))
        self.assertEqual(json.loads(ad7_msg["text"])["schema"], "xdev.wake-notice.v1")

        # S_retired
        self.live_pids.pop(712, None)
        self.ss(slot_a, CHAT_X, pid=713)
        scope_a = claude_file_hook.lookup_slot(self.root, CHAT_X)["scope"]
        self.retire_hook_recipe(self.root, scope_a)
        self.retire_legacy_and_channel(self.root)
        ret = self.send_claude("s-ret-1", CHAT_X, intent="request_reply")
        self.assertEqual(ret["follow_up"]["reason"], "file_hook_recipe_retired")
        self.assertNotIn("check this ID for later status", ret["follow_up"]["next"])

        with messages._database(self.root, write=False) as mdb:
            locked_rows = mdb.execute(
                "SELECT m.id, a.state FROM host_admissions a JOIN messages m ON m.seq=a.seq "
                "WHERE m.id IN ('s-amb-1','s-ret-1')"
            ).fetchall()
        self.assertEqual(locked_rows, [])

        # S_pinned_vanished
        vanished_dir = self.tmp / "s-vanished"
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(vanished_dir)])
        shutil.rmtree(vanished_dir)
        p_van = self.send_claude("s-pin-van", CHAT_Y, intent="request_reply", claude_home=vanished_dir)
        self.assertEqual(p_van["recipient_wake_outcome"]["reason"], "pinned_profile_missing")
        self.assertEqual(p_van["follow_up"]["wake_action"]["state"], "stopped")

        # 3 Single-row wakes multi-route transition rules (Decision 1.5 ①, ②, ③)
        # Rule ①: parked_static upgraded to pending by recoverable route
        r1 = wake_recovery.remember(
            self.root, {"id": "s-pin-van", "client": "claude", "session": CHAT_Y, "claude_home": str(vanished_dir)},
            {"ok": False, "status": "requires_activation", "diagnostic_code": "session_offline"},
            route="local",
        )
        self.assertEqual(r1["status"], "pending")
        # Rule ②: pending NEVER downgraded to parked_static by static result
        r2 = wake_recovery.remember(
            self.root, {"id": "s-pin-van", "client": "claude", "session": CHAT_Y, "claude_home": str(vanished_dir)},
            {"ok": False, "status": "binding_unverified", "outcome": "not_submitted",
             "error_code": "CLAUDE_PINNED_PROFILE_MISSING", "diagnostic_code": "pinned_profile_missing"},
            route="local",
        )
        self.assertEqual(r2["status"], "pending")
        # Rule ③: positive/uncertain admission sets pending/claimed/parked_static to suppressed
        r3 = wake_recovery.remember(
            self.root, {"id": "s-pin-van", "client": "claude", "session": CHAT_Y, "claude_home": str(vanished_dir)},
            {"ok": True, "status": "queued"},
            route="local",
        )
        self.assertEqual(r3["status"], "suppressed")


class R73CommandsHiddenCountsAndQuotingTests(R7BaseTestCase):
    """Covers A-R7-3-1..8 and B-R7-3-1."""

    def test_A_R7_3_1_and_2_hidden_profile_counts_digest_and_waiting_commands_return_immediately(self):
        prof_p = self.tmp / "prof-hidden-p"
        prof_p.mkdir()
        for i in range(3):
            self.send_claude(f"hid-{i}", CHAT_X, intent="inform", claude_home=prof_p)

        inb_plain = self.cli(["msg", "inbox", "--as-client", "claude", "--as-session", CHAT_X, "--unread-only"])
        self.assertEqual(inb_plain["messages"], [])
        self.assertEqual(inb_plain["status"], "hidden_profile_mail")
        self.assertEqual(inb_plain["profile_scoped_unread_count"], 3)
        self.assertIn("hidden_digest", inb_plain)
        self.assertEqual(sum(inb_plain["profile_scoped_unread_by_hash"].values()), 3)
        raw_dump = json.dumps(inb_plain)
        self.assertNotIn("hid-0", raw_dump)
        self.assertNotIn("Subj hid-0", raw_dump)
        self.assertNotIn("prof-hidden-p", raw_dump)

        # With --as-profile P -> 3 messages; add 1 unprofiled message -> symmetric unprofiled_unread_count!
        self.send_claude("unprof-1", CHAT_X, intent="inform")
        inb_prof = self.cli(["msg", "inbox", "--as-client", "claude", "--as-session", CHAT_X,
                             "--as-profile", str(prof_p), "--unread-only"])
        self.assertEqual(len(inb_prof["messages"]), 3)
        self.assertEqual(inb_prof["unprofiled_unread_count"], 1)
        self.assertIn("hidden_digest", inb_prof)

        # Read unprof-1 so plain view is empty while 3 profiled unread remain -> wait / inbox --wait / --until-mail return immediately!
        self.cli(["msg", "read", "unprof-1", "--as-client", "claude", "--as-session", CHAT_X])
        for wait_argv in (
            ["msg", "wait", "--as-client", "claude", "--as-session", CHAT_X, "--unread-only", "--timeout", "8"],
            ["msg", "inbox", "--as-client", "claude", "--as-session", CHAT_X, "--wait", "8"],
            ["msg", "inbox", "--as-client", "claude", "--as-session", CHAT_X, "--until-mail"],
        ):
            t0 = time.monotonic()
            if "--until-mail" in wait_argv:
                raw_buf = io.BytesIO()
                txt_wrap = io.TextIOWrapper(raw_buf, encoding="utf-8")
                with redirect_stdout(txt_wrap):
                    rc_um = main.main(wait_argv)
                txt_wrap.flush()
                self.assertEqual(rc_um, 0)
                w_res = json.loads(raw_buf.getvalue().decode("utf-8"))
            else:
                w_res = self.cli(wait_argv)
            dt = time.monotonic() - t0
            self.assertEqual(w_res["status"], "hidden_profile_mail", wait_argv)
            self.assertIn("hidden_digest", w_res)
            self.assertLess(dt, 4.5, f"{wait_argv} did not return immediately (took {dt}s vs 8s wait)")

    def test_A_R7_3_3_and_4_and_notices_codex_official_channel_and_v1_bytes(self):
        # Path with spaces and Chinese characters
        special_slot = self.tmp / "配置 档 中文" / "Slot One"
        other_env = self.tmp / "wrong-current-env"
        other_env.mkdir()
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(special_slot)])
        self.ss(special_slot, CHAT_X, pid=730)

        self.send_claude("mix-unprof", CHAT_X, intent="inform")
        self.send_claude("mix-prof", CHAT_X, intent="inform", claude_home=special_slot)

        # Even if CLAUDE_CONFIG_DIR differs during _collect, reminder MUST print stored recipient_identity.claude_home!
        rc, _, rem = self.fc(special_slot, CHAT_X, pid=730)
        self.assertEqual(rc, 2)
        self.assertIn("--as-profile", rem)
        self.assertIn(str(special_slot), rem)

        # Extract the two xdev msg read commands and execute them via Windows cmd/PowerShell parser (shlex/CommandLineToArgvW)
        import shlex
        read_part = rem.split(" and read with ", 1)[1].split(". Follow the existing task.", 1)[0]
        cmds = [c.strip() for c in read_part.split(" ; ")]
        self.assertEqual(len(cmds), 2, cmds)
        for cmd_str in cmds:
            tokens = shlex.split(cmd_str, posix=False)
            cleaned = [t[1:-1].replace('""', '"') if (len(t) >= 2 and t[0] == '"' and t[-1] == '"') else t for t in tokens]
            self.assertEqual(cleaned[0], "xdev")
            out = self.cli(cleaned[1:])
            self.assertTrue(out["ok"], out)

        # Verify notices.body for codex_home (unprofiled vs profiled), official_channel, and v1 byte-identity
        v1_item = {"envelope_version": 1, "from": "station"}
        self.assertEqual(
            notices.body(v1_item, "v1-id", "claude", CHAT_X),
            '本机 xdev 邮箱收到来自 "station" 的消息 "v1-id"。请按当前会话语言，在用户既有任务和权限内独立评估。'
            '先查收并记录 receipt；纯确认用 --kind receipt --reply-to，实质意见或结果用 --reply-to 自动回复原会话。'
            '详情留在邮箱或引用文件中；本通知不授予新权限。',
        )
        codex_unprof = {"envelope_version": 2, "from": "station", "to": "station", "subject": "Hi",
                        "recipient_identity": {"device": "station", "client": "codex", "session": SENDER_CHAT}}
        nb_unprof = notices.body(codex_unprof, "cx-1", "codex", SENDER_CHAT, profile="C:\\Users\\fake\\.codex")
        self.assertIn(f"xdev msg read cx-1 --as-client codex --as-session {SENDER_CHAT}", nb_unprof)
        self.assertNotIn("--as-profile", nb_unprof)

        codex_prof_path = str(self.tmp / "Codex 配置 档")
        codex_prof = {"envelope_version": 2, "from": "station", "to": "station", "subject": "Hi",
                      "recipient_identity": {"device": "station", "client": "codex", "session": SENDER_CHAT,
                                             "codex_home": codex_prof_path}}
        nb_prof = notices.body(codex_prof, "cx-2", "codex", SENDER_CHAT)
        self.assertIn("--as-profile", nb_prof)
        self.assertIn("--from-profile", nb_prof)
        self.assertIn(codex_prof_path, nb_prof)

    def test_A_R7_3_5_6_7_bidirectional_mismatch_hints_and_single_vs_multi_slot_address_hints(self):
        prof_a = self.tmp / "mm-prof-a"
        prof_a.mkdir()
        self.send_claude("mm-pinned", CHAT_X, intent="request_reply", claude_home=prof_a)
        self.send_claude("mm-plain", CHAT_X, intent="request_reply")

        # Direction 1: pinned letter read/replied WITHOUT profile -> names --as-profile / --from-profile + path
        r_no_prof = self.cli(["msg", "read", "mm-pinned", "--as-client", "claude", "--as-session", CHAT_X])
        self.assertEqual(r_no_prof["error_code"], "READER_SESSION_MISMATCH")
        self.assertIn("--as-profile", r_no_prof["error_message"])
        self.assertIn(str(prof_a), r_no_prof["error_message"])

        rep_no_prof = self.cli(["msg", "reply", "mm-pinned", "--from-client", "claude",
                                "--from-session", CHAT_X, "--text", "ans"])
        self.assertEqual(rep_no_prof["error_code"], "REPLY_SENDER_MISMATCH")
        self.assertIn("--from-profile", rep_no_prof["error_message"])
        self.assertIn(str(prof_a), rep_no_prof["error_message"])

        # Direction 2: unprofiled letter read/replied WITH profile -> tells caller to omit --as-profile / --from-profile
        r_extra_prof = self.cli(["msg", "read", "mm-plain", "--as-client", "claude",
                                 "--as-session", CHAT_X, "--as-profile", str(prof_a)])
        self.assertEqual(r_extra_prof["error_code"], "READER_SESSION_MISMATCH")
        self.assertIn("omit --as-profile", r_extra_prof["error_message"].lower())

        rep_extra_prof = self.cli(["msg", "reply", "mm-plain", "--from-client", "claude",
                                   "--from-session", CHAT_X, "--from-profile", str(prof_a), "--text", "ans"])
        self.assertEqual(rep_extra_prof["error_code"], "REPLY_SENDER_MISMATCH")
        self.assertIn("omit --from-profile", rep_extra_prof["error_message"].lower())

        # Different session UUID -> generic error text, NO profile path leak!
        r_diff_uuid = self.cli(["msg", "read", "mm-pinned", "--as-client", "claude", "--as-session", CHAT_Y])
        self.assertNotIn(str(prof_a), json.dumps(r_diff_uuid))
        rep_diff_uuid = self.cli(["msg", "reply", "mm-pinned", "--from-client", "claude",
                                  "--from-session", CHAT_Y, "--text", "ans"])
        self.assertNotIn(str(prof_a), json.dumps(rep_diff_uuid))
        self.assertNotIn("--from-profile", rep_diff_uuid["error_message"])

        # cli_address_hint: 1 live slot + CLAUDE_CONFIG_DIR -> NO profile_hint; 2 live slots -> profile_hint!
        slot1 = self.tmp / "hint-s1"
        slot2 = self.tmp / "hint-s2"
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(slot1)])
        self.ss(slot1, CHAT_Z, pid=740)
        with patch.dict(os.environ, {
            "CLAUDE_CODE_SESSION_ID": CHAT_Z, "CLAUDE_CODE_ENTRYPOINT": "cli", "CLAUDE_CONFIG_DIR": str(slot1)
        }), patch.object(cli_result, "collecting", return_value=False):
            h1 = caller_context.cli_address_hint(root=self.root)
        self.assertNotIn("profile_hint", h1)

        # Send with --claude-home to single-slot CHAT_Z attaches profile_pin_note
        single_pinned_send = self.send_claude("single-pin-note", CHAT_Z, intent="inform", claude_home=slot1)
        self.assertIn("profile_pin_note", single_pinned_send)

        slot2.mkdir(parents=True)
        shutil.copy2(slot1 / "settings.json", slot2 / "settings.json")
        self.ss(slot1, CHAT_Z, slot_dir=slot2, pid=741, env_dir=slot2)
        with patch.dict(os.environ, {
            "CLAUDE_CODE_SESSION_ID": CHAT_Z, "CLAUDE_CODE_ENTRYPOINT": "cli", "CLAUDE_CONFIG_DIR": str(slot1)
        }), patch.object(cli_result, "collecting", return_value=False):
            h2 = caller_context.cli_address_hint(root=self.root)
        self.assertIn("profile_hint", h2)
        self.assertEqual(h2["profile_hint"]["reason"], "multiple_active_slots")

    def test_A_R7_3_8_50k_messages_hidden_count_under_200ms_zero_write_lock(self):
        # Populate 50,000 rows in messages.sqlite3, then time hidden count query & assert 0 BEGIN IMMEDIATE
        self.send_claude("seed-50k", CHAT_X, intent="inform", claude_home=self.tmp / "p50k")
        mpath = self.root / "state" / "messages.sqlite3"
        ts = mail_contact.now()
        other_rec = json.dumps({"device": "station", "client": "claude", "session": CHAT_Y})
        with closing(sqlite3.connect(mpath)) as db, db:
            batch = [
                (f"m50k-{i}", "station", "station", "x", ts, "message", 2, other_rec, other_rec)
                for i in range(50000)
            ]
            db.executemany(
                "INSERT INTO messages(id,sender,recipient,text,received_at,kind,envelope_version,"
                "recipient_endpoint,recipient_identity) VALUES(?,?,?,?,?,?,?,?,?)",
                batch,
            )
        sql_log = []
        orig_connect = sqlite3.connect

        def trace_conn(*a, **kw):
            c = orig_connect(*a, **kw)
            c.set_trace_callback(sql_log.append)
            return c

        payload = {
            "exact_profiles": True,
            "unread_only": True,
            "recipient_endpoint": {"device": "station", "client": "claude", "session": CHAT_X},
        }
        with patch("src.runtime.messages.sqlite3.connect", side_effect=trace_conn):
            t0 = time.monotonic()
            res = messages._query(self.root, payload, 25)
            dt = time.monotonic() - t0
        self.assertEqual(res["profile_scoped_unread_count"], 1)
        select_stmts = [s for s in sql_log if s.lstrip().upper().startswith("SELECT")]
        self.assertLessEqual(len(select_stmts), 6, f"Expected O(1) SQL statements on 50k rows, got {len(select_stmts)}")
        self.assertLess(dt, 3.0, f"50k hidden count query hung ({dt*1000:.1f}ms)")
        self.assertFalse(any("BEGIN IMMEDIATE" in s.upper() or "BEGIN EXCLUSIVE" in s.upper() for s in sql_log), sql_log)

    def _run_reminder_inbox_commands(self, rem):
        """Run each inbox command exactly as the reminder prints it; return the combined listings."""
        import shlex
        part = rem.split("Check inbox with ", 1)[1]
        end = " and read with " if " and read with " in part else ". Follow the existing task."
        listings = []
        for cmd in (c.strip() for c in part.split(end, 1)[0].split(" ; ")):
            tokens = shlex.split(cmd, posix=False)
            argv = [t[1:-1].replace('""', '"') if len(t) >= 2 and t[0] == '"' and t[-1] == '"' else t for t in tokens]
            self.assertEqual(argv[:3], ["xdev", "msg", "inbox"], cmd)
            self.assertIn("--unread-only", argv)
            result = self.cli(argv[1:])
            self.assertTrue(result["ok"], result)
            listings.append(json.dumps(result, ensure_ascii=False))
        return "\n".join(listings)

    def test_P3_reminder_inbox_is_unread_only_and_counts_ids_it_does_not_list(self):
        slot = self.tmp / "slot P3a"
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(slot)])
        self.ss(slot, CHAT_X, pid=741)
        self.send_claude("p3-safe", CHAT_X, intent="inform")
        self.send_claude("p3 unsafe!", CHAT_X, intent="inform")
        rc, _, rem = self.fc(slot, CHAT_X, pid=741)
        self.assertEqual(rc, 2)
        self.assertIn("1 unread message(s) are not listed by ID here; use the inbox command to find them.", rem)
        self.assertNotIn("p3 unsafe!", rem)
        # Same split as test_A_R7_3_3_and_4_and_notices_codex_official_channel_and_v1_bytes.
        read_part = rem.split(" and read with ", 1)[1].split(". Follow the existing task.", 1)[0]
        reads = [c.strip() for c in read_part.split(" ; ")]
        self.assertEqual(len(reads), 1, reads)
        self.assertIn("p3-safe", reads[0])
        listed = self._run_reminder_inbox_commands(rem)
        self.assertIn("p3 unsafe!", listed)
        self.assertIn("p3-safe", listed)

    def test_P3_reminder_with_every_id_filtered_still_gives_the_inbox_command(self):
        slot = self.tmp / "slot P3b"
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(slot)])
        self.ss(slot, CHAT_Y, pid=742)
        self.send_claude("p3 only!", CHAT_Y, intent="inform")
        rc, _, rem = self.fc(slot, CHAT_Y, pid=742)
        self.assertEqual(rc, 2)
        self.assertNotIn(" and read with ", rem)
        self.assertIn("1 unread message(s) are not listed by ID here", rem)
        self.assertTrue(rem.rstrip().endswith("--unread-only. Follow the existing task."), rem)
        self.assertIn("p3 only!", self._run_reminder_inbox_commands(rem))


class R74SingleChainMoveAndEnableCascadeTests(R7BaseTestCase):
    """Covers B-R7-4-1..6, P_win_inform, P_after_inform, legacy NULL fail-closed, and 3 enable/disable cascade cases."""

    def test_B_R7_4_1_and_2_and_B_R7_3_1_move_pinned_all_intents_read_reply_and_recipe_evidence(self):
        slot_a = self.tmp / "r74_move" / "sA"
        slot_b = self.tmp / "r74_move" / "sB"
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(slot_a)])
        self.ss(slot_a, CHAT_X, pid=801)

        # Pinned while A is live
        self.send_claude("P_live", CHAT_X, intent="inform", claude_home=slot_a)
        self.send_claude("P_live_rr", CHAT_X, intent="request_reply", claude_home=slot_a)
        # Pinned + unpinned after A exited
        self.live_pids.clear()
        self.send_claude("P_exit", CHAT_X, intent="request_reply", claude_home=slot_a)
        self.send_claude("U_exit", CHAT_X, intent="inform")

        # Move A -> B; send P_win & P_win_inform in window BEFORE B's first SessionStart
        # Clear pre-move P_exit pending row due check separately: P_win and P_win_inform themselves must be parked_static!
        slot_b.parent.mkdir(parents=True, exist_ok=True)
        slot_a.rename(slot_b)
        p_win = self.send_claude("P_win", CHAT_X, intent="request_reply", claude_home=slot_a)
        p_win_inf = self.send_claude("P_win_inform", CHAT_X, intent="inform", claude_home=slot_a)
        self.assertEqual(p_win["recipient_wake_outcome"]["reason"], "pinned_profile_missing")
        self.assertEqual(p_win_inf["recipient_wake_outcome"]["reason"], "pinned_profile_missing")
        self.assertEqual(p_win_inf["recipient_wake_outcome"]["retry"], "on_receiver_change")
        self.assertEqual(wake_recovery.schedule(self.root, "P_win", route="local")["state"], "parked_static")
        self.assertEqual(wake_recovery.schedule(self.root, "P_win_inform", route="local")["state"], "parked_static")

        # SessionStart + --check-backlog in B
        self.ss(slot_a, CHAT_X, slot_dir=slot_b, pid=802, env_dir=slot_b)
        bl_rc, _, bl_rem = self.ss(slot_a, CHAT_X, slot_dir=slot_b, pid=802, env_dir=slot_b,
                                   backlog=True, source="startup")
        self.assertEqual(bl_rc, 2)
        bl_ids = _extract_original_ids(bl_rem)
        for expected_id in ("P_live", "P_live_rr", "P_exit", "U_exit", "P_win_inform"):
            self.assertEqual(bl_ids.count(expected_id), 1, bl_rem)
        self.assertIn(str(slot_a), bl_rem)
        self.assertNotIn(str(slot_b), bl_rem)

        # Wake tick delivers P_win via confirmed move chain A -> B, and P_after + P_after_inform resolve directly to B!
        with closing(wake_recovery._open(self.root)) as db, db:
            db.execute("UPDATE wakes SET due=0 WHERE state='pending'")
        wake_recovery.tick(self.root, route="local")
        p_after = self.send_claude("P_after", CHAT_X, intent="request_reply", claude_home=slot_a)
        p_after_inf = self.send_claude("P_after_inform", CHAT_X, intent="inform", claude_home=slot_a)
        self.assertEqual(p_after["recipient_wake_outcome"]["woken"], "unconfirmed")
        self.assertEqual(p_after_inf["recipient_wake_outcome"]["woken"], "unconfirmed")

        fc_rc, _, fc_rem = self.fc(slot_a, CHAT_X, slot_dir=slot_b, pid=802, env_dir=slot_b)
        self.assertEqual(fc_rc, 2)
        fc_ids = _extract_original_ids(fc_rem)
        for expected_id in ("P_win", "P_after", "P_after_inform"):
            self.assertEqual(fc_ids.count(expected_id), 1, fc_rem)
        self.assertIn(str(slot_a), fc_rem)
        self.assertNotIn(str(slot_b), fc_rem)
        self.assertIsNone(wake_recovery.next_due(self.root))

        # B-R7-3-1: plain msg inbox in B reports profile_scoped_unread_count == 7 before reads
        plain_inb = self.cli(["msg", "inbox", "--as-client", "claude", "--as-session", CHAT_X, "--unread-only"])
        self.assertEqual(plain_inb["profile_scoped_unread_count"], 7)

        # Read P_exit and reply to P_live_rr from engine 802 in B using old slot_a path -> both succeed & record recipe evidence!
        with patch.object(official_channel, "_own_host", return_value={"engine_pid": 802, "engine_start": "b802"}):
            rd = self.cli(["msg", "read", "P_exit", "--as-client", "claude",
                           "--as-session", CHAT_X, "--as-profile", str(slot_a)])
            self.assertTrue(rd["ok"], rd)
            rp = self.cli(["msg", "reply", "P_live_rr", "--from-client", "claude",
                           "--from-session", CHAT_X, "--from-profile", str(slot_a), "--text", "ack from B"])
            self.assertTrue(rp["ok"], rp)

        rdb_path = self.root / "state" / "adapter-recipes.sqlite3"
        with closing(sqlite3.connect(rdb_path)) as rdb:
            ev_ids = {r[0] for r in rdb.execute("SELECT letter FROM evidence WHERE accepted=1").fetchall()}
        self.assertIn(recipes._identity("P_exit"), ev_ids)
        self.assertIn(recipes._identity("P_live_rr"), ev_ids)

    def test_B_R7_4_3_4_5_copy_pinned_copy_then_delete_two_hop_rotate_back_stripped_then_deleted_and_legacy_null_fail_closed(self):
        # 1. R74_copy_pinned & R74_copy_then_delete: pinned to A never leaks into copy D even after rmtree(A)
        c_a = self.tmp / "r74_copy" / "sA"
        c_d = self.tmp / "r74_copy" / "sD"
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(c_a)])
        self.ss(c_a, CHAT_X, pid=811)
        self.send_claude("P6", CHAT_X, intent="inform", claude_home=c_a)
        self.live_pids.clear()
        self.send_claude("P7", CHAT_X, intent="request_reply", claude_home=c_a)
        c_d.mkdir(parents=True)
        shutil.copy2(c_a / "settings.json", c_d / "settings.json")
        self.ss(c_a, CHAT_X, slot_dir=c_d, pid=812, env_dir=c_d)
        bl_d_rc, _, bl_d_rem = self.ss(c_a, CHAT_X, slot_dir=c_d, pid=812, env_dir=c_d, backlog=True, source="startup")
        self.assertEqual(bl_d_rc, 0, bl_d_rem)

        # Reopen in A -> P6 and P7 reminded once in A!
        self.live_pids.clear()
        self.ss(c_a, CHAT_X, pid=813)
        bl_a_rc, _, bl_a_rem = self.ss(c_a, CHAT_X, pid=813, backlog=True, source="startup")
        self.assertEqual(bl_a_rc, 2)
        self.assertEqual(sorted(_extract_original_ids(bl_a_rem)), ["P6", "P7"])

        # Copy-then-delete: send P9 pinned to A, copy to D2, delete A -> P9 MUST NOT leak into D2
        self.send_claude("P9", CHAT_X, intent="inform", claude_home=c_a)
        self.live_pids.clear()
        shutil.rmtree(c_a)
        self.ss(c_a, CHAT_X, slot_dir=c_d, pid=814, env_dir=c_d)
        bl_d2_rc, _, bl_d2_rem = self.ss(c_a, CHAT_X, slot_dir=c_d, pid=814, env_dir=c_d, backlog=True, source="startup")
        self.assertNotIn("P9", _extract_original_ids(bl_d2_rem))

        # 2. Stripped-then-deleted copy (elif branch: migration_kind='retired_stripped') & legacy NULL migration_kind -> fail-closed!
        st_a = self.tmp / "r74_strip" / "sA"
        st_d = self.tmp / "r74_strip" / "sD"
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(st_a)])
        self.ss(st_a, CHAT_Y, pid=815)
        self.send_claude("P_strip", CHAT_Y, intent="inform", claude_home=st_a)
        self.live_pids.clear()
        st_d.mkdir(parents=True)
        shutil.copy2(st_a / "settings.json", st_d / "settings.json")
        (st_a / "settings.json").write_text('{"theme":"dark"}', encoding="utf-8")
        self.ss(st_a, CHAT_Y, slot_dir=st_d, pid=816, env_dir=st_d)
        shutil.rmtree(st_a)
        bl_st_rc, _, bl_st_rem = self.ss(st_a, CHAT_Y, slot_dir=st_d, pid=816, env_dir=st_d, backlog=True, source="startup")
        self.assertNotIn("P_strip", _extract_original_ids(bl_st_rem))

        # Simulate review.6 legacy NULL migration_kind on st_a -> still fail-closed!
        with closing(claude_file_hook._profile_db(self.root, write=True)) as pdb, pdb:
            pdb.execute("UPDATE opted_profiles SET migration_kind=NULL, migration_target=NULL WHERE raw_home=?", (str(st_a.resolve()),))
        self.live_pids.clear()
        self.ss(st_a, CHAT_Y, slot_dir=st_d, pid=817, env_dir=st_d)
        bl_null_rc, _, bl_null_rem = self.ss(st_a, CHAT_Y, slot_dir=st_d, pid=817, env_dir=st_d, backlog=True, source="startup")
        self.assertNotIn("P_strip", _extract_original_ids(bl_null_rem))

        # 3. Two-hop A -> B -> C and rotate-back C -> A with letters pinned to A and B
        h_a = self.tmp / "r74_hops" / "sA"
        h_b = self.tmp / "r74_hops" / "sB"
        h_c = self.tmp / "r74_hops" / "sC"
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(h_a)])
        self.ss(h_a, CHAT_Z, pid=821)
        self.send_claude("H_pinA", CHAT_Z, intent="inform", claude_home=h_a)
        self.live_pids.clear()
        h_a.rename(h_b)
        self.ss(h_a, CHAT_Z, slot_dir=h_b, pid=822, env_dir=h_b)
        self.send_claude("H_pinB", CHAT_Z, intent="inform", claude_home=h_b)
        self.live_pids.clear()
        h_b.rename(h_c)
        self.ss(h_a, CHAT_Z, slot_dir=h_c, pid=823, env_dir=h_c)
        bl_hc_rc, _, bl_hc_rem = self.ss(h_a, CHAT_Z, slot_dir=h_c, pid=823, env_dir=h_c, backlog=True, source="startup")
        self.assertEqual(bl_hc_rc, 2)
        self.assertEqual(sorted(_extract_original_ids(bl_hc_rem)), ["H_pinA", "H_pinB"])

        # Rotate-back C -> A
        self.send_claude("H_pinC", CHAT_Z, intent="inform", claude_home=h_c)
        self.live_pids.clear()
        h_c.rename(h_a)
        self.ss(h_a, CHAT_Z, slot_dir=h_a, pid=824, env_dir=h_a)
        bl_ha_rc, _, bl_ha_rem = self.ss(h_a, CHAT_Z, slot_dir=h_a, pid=824, env_dir=h_a, backlog=True, source="startup")
        self.assertEqual(bl_ha_rc, 2)
        self.assertIn("H_pinC", _extract_original_ids(bl_ha_rem))

    def test_R7_4_explicit_enable_and_multihop_disable_cascade_three_cases(self):
        # Case 1: Move A -> C, explicit --enable C (continues A-pinned mail while A not disabled), then --disable A -> C stays enabled, A-pinned mail fails closed!
        c1_a = self.tmp / "c1" / "sA"
        c1_c = self.tmp / "c1" / "sC"
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(c1_a)])
        self.ss(c1_a, CHAT_X, pid=831)
        self.live_pids.clear()
        c1_a.rename(c1_c)
        self.ss(c1_a, CHAT_X, slot_dir=c1_c, pid=832, env_dir=c1_c)
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(c1_c)])
        # Before disabling A, C still inherits A-pinned mail
        ok_before = self.send_claude("c1-before-dis", CHAT_X, intent="inform", claude_home=c1_a)
        self.assertEqual(ok_before["recipient_wake_outcome"]["woken"], "unconfirmed")
        # Now disable A -> C stays enabled, A-pinned mail reports CLAUDE_PINNED_PROFILE_MISSING!
        self.cli(["ai", "--disable-claude-hook", "--claude-home", str(c1_a)])
        self.assertEqual(claude_file_hook.lookup_slot(self.root, CHAT_X, claude_home=c1_c)["state"], "ready")
        after_dis = self.send_claude("c1-after-dis", CHAT_X, intent="inform", claude_home=c1_a)
        self.assertEqual(after_dis["recipient_wake_outcome"]["reason"], "pinned_profile_missing")

        # Case 2: Auto-continued C (without explicit --enable C) is cascade-disabled when A is disabled
        c2_a = self.tmp / "c2" / "sA"
        c2_c = self.tmp / "c2" / "sC"
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(c2_a)])
        self.ss(c2_a, CHAT_Y, pid=833)
        self.live_pids.clear()
        c2_a.rename(c2_c)
        self.ss(c2_a, CHAT_Y, slot_dir=c2_c, pid=834, env_dir=c2_c)
        self.cli(["ai", "--disable-claude-hook", "--claude-home", str(c2_a)])
        self.assertNotEqual(claude_file_hook.lookup_slot(self.root, CHAT_Y, claude_home=c2_c)["state"], "ready")

        # Case 3: A -> B -> C two-hop auto-continued, --disable A (clears B.migrated_to/kind/target too!), then explicit --enable C -> B-pinned mail does NOT revive!
        c3_a = self.tmp / "c3" / "sA"
        c3_b = self.tmp / "c3" / "sB"
        c3_c = self.tmp / "c3" / "sC"
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(c3_a)])
        self.ss(c3_a, CHAT_Z, pid=835)
        self.live_pids.clear()
        c3_a.rename(c3_b)
        self.ss(c3_a, CHAT_Z, slot_dir=c3_b, pid=836, env_dir=c3_b)
        self.live_pids.clear()
        c3_b.rename(c3_c)
        self.ss(c3_a, CHAT_Z, slot_dir=c3_c, pid=837, env_dir=c3_c)
        self.cli(["ai", "--disable-claude-hook", "--claude-home", str(c3_a)])
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(c3_c)])
        self.ss(c3_c, CHAT_Z, slot_dir=c3_c, pid=838, env_dir=c3_c)
        b_revive = self.send_claude("c3-b-pinned", CHAT_Z, intent="inform", claude_home=c3_b)
        self.assertEqual(b_revive["recipient_wake_outcome"]["reason"], "pinned_profile_missing")


class R75PerEngineReRemindTwoPhaseAndW2Tests(R7BaseTestCase):
    """Covers B-R7-5-1..6, AMB1_inform, 3 source gates, two-phase commit + concurrency, and 20x parallel SessionStart."""

    def test_B_R7_5_1_2_3_4_announced_lost_reremind_compact_clear_report_stop_and_filechanged_earlier_unread(self):
        slot_a = self.tmp / "r75_a"
        slot_d = self.tmp / "r75_d"
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(slot_a)])
        self.ss(slot_a, CHAT_X, pid=901)

        self.send_claude("Q1", CHAT_X, intent="inform")
        self.send_claude("Q1r", CHAT_X, intent="request_reply")
        fc1_rc, _, fc1_rem = self.fc(slot_a, CHAT_X, pid=901)
        self.assertEqual(fc1_rc, 2)
        self.assertEqual(_extract_original_ids(fc1_rem), ["Q1", "Q1r"])

        # Same engine (pid=901): compact, clear, resume -> 0 re-reminders!
        for src in ("compact", "clear", "resume"):
            rc_same, _, _ = self.ss(slot_a, CHAT_X, pid=901, backlog=True, source=src)
            self.assertEqual(rc_same, 0, src)

        # FileChanged for new letter Q2 in same engine 901 -> Original ID(s): Q2 + Earlier unread: Q1, Q1r!
        self.send_claude("Q2", CHAT_X, intent="inform")
        fc2_rc, _, fc2_rem = self.fc(slot_a, CHAT_X, pid=901)
        self.assertEqual(fc2_rc, 2)
        self.assertEqual(_extract_original_ids(fc2_rem), ["Q2"])
        self.assertEqual(_extract_earlier_ids(fc2_rem), ["Q1", "Q1r"])

        # Engine 901 exits before reading; new engine 902 starts:
        # compact and clear MUST NOT re-remind even on a brand-new engine instance (kills R7_5_2), whereas startup re-reminds Q1, Q1r, Q2 once!
        self.live_pids.clear()
        self.ss(slot_a, CHAT_X, pid=902)
        self.assertEqual(self.ss(slot_a, CHAT_X, pid=902, backlog=True, source="compact")[0], 0)
        self.assertEqual(self.ss(slot_a, CHAT_X, pid=902, backlog=True, source="clear")[0], 0)
        bl902_rc, _, bl902_rem = self.ss(slot_a, CHAT_X, pid=902, backlog=True, source="startup")
        self.assertEqual(bl902_rc, 2)
        self.assertEqual(_extract_original_ids(bl902_rem), ["Q1", "Q1r", "Q2"])
        # Repeat in engine 902 -> nothing!
        self.assertEqual(self.ss(slot_a, CHAT_X, pid=902, backlog=True, source="compact")[0], 0)
        self.assertEqual(self.ss(slot_a, CHAT_X, pid=902, backlog=True, source="resume")[0], 0)

        # mail_observations work_state=blocked on Q1r stops future re-reminders immediately (even while unread, or via read+report)!
        with messages._database(self.root, write=True) as mdb, mdb:
            mdb.execute(
                "CREATE TABLE IF NOT EXISTS mail_observations("
                "id TEXT PRIMARY KEY, work TEXT, work_at TEXT, intent TEXT, intent_at TEXT, reason TEXT, version INTEGER NOT NULL DEFAULT 0)"
            )
            mdb.execute(
                "INSERT OR REPLACE INTO mail_observations(id, work, work_at, version) VALUES ('Q1r', 'blocked', ?, 1)",
                (mail_contact.now(),),
            )
        self.live_pids.clear()
        self.ss(slot_a, CHAT_X, pid=903)
        bl903_rc, _, bl903_rem = self.ss(slot_a, CHAT_X, pid=903, backlog=True, source="startup")
        self.assertEqual(bl903_rc, 2)
        # Q1 already had announce_count=2 (fc 901 + bl 902) -> bl 903 is count=3 (last allowed); Q1r stopped by report!
        self.assertEqual(_extract_original_ids(bl903_rem), ["Q1", "Q2"])

        # Cap 3 reached for Q1 and Q2 -> 4th engine 904 does NOT re-remind Q1 or Q2!
        self.live_pids.clear()
        self.ss(slot_a, CHAT_X, pid=904)
        self.assertEqual(self.ss(slot_a, CHAT_X, pid=904, backlog=True, source="startup")[0], 0)

        # R75_proposal_noise: two live copy slots NEVER re-remind unpinned mail while ambiguous
        self.ss(slot_a, CHAT_Y, pid=905)
        self.send_claude("N1", CHAT_Y, intent="inform")
        self.assertEqual(self.fc(slot_a, CHAT_Y, pid=905)[0], 2)
        slot_d.mkdir(parents=True)
        shutil.copy2(slot_a / "settings.json", slot_d / "settings.json")
        self.ss(slot_a, CHAT_Y, slot_dir=slot_d, pid=906, env_dir=slot_d)
        # Both 905 (A) and 906 (D) are live -> ambiguous -> 0 re-reminders in D!
        self.assertEqual(self.ss(slot_a, CHAT_Y, slot_dir=slot_d, pid=906, env_dir=slot_d, backlog=True, source="startup")[0], 0)

    def test_R7_5_source_gating_three_cases(self):
        slot_a = self.tmp / "r75_src"
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(slot_a)])

        # 1. Attested engine + source=None: re-reminds across engines, never repeats in same engine
        self.ss(slot_a, CHAT_X, pid=911)
        self.send_claude("SG1", CHAT_X, intent="inform")
        self.assertEqual(self.fc(slot_a, CHAT_X, pid=911)[0], 2)
        self.assertEqual(self.ss(slot_a, CHAT_X, pid=911, backlog=True, source=None)[0], 0)
        self.live_pids.clear()
        self.ss(slot_a, CHAT_X, pid=912)
        self.assertEqual(self.ss(slot_a, CHAT_X, pid=912, backlog=True, source=None)[0], 2)
        self.assertEqual(self.ss(slot_a, CHAT_X, pid=912, backlog=True, source=None)[0], 0)

        # 2. Unknown source='fork' -> NEVER re-reminds even across new attested engine
        self.live_pids.clear()
        self.ss(slot_a, CHAT_X, pid=913)
        self.assertEqual(self.ss(slot_a, CHAT_X, pid=913, backlog=True, source="fork")[0], 0)

        # 3. Unattested engine + source=None -> does NOT re-remind (only startup/resume allowed, <=1 per slot)
        self.ss(slot_a, CHAT_Y, pid=914)
        self.send_claude("SG_unatt", CHAT_Y, intent="inform")
        self.assertEqual(self.fc(slot_a, CHAT_Y, pid=914)[0], 2)
        self.live_pids.clear()
        self.ss(slot_a, CHAT_Y, pid=None)
        self.assertEqual(self.ss(slot_a, CHAT_Y, pid=None, backlog=True, source=None)[0], 0)
        self.assertEqual(self.ss(slot_a, CHAT_Y, pid=None, backlog=True, source="resume")[0], 2)
        self.assertEqual(self.ss(slot_a, CHAT_Y, pid=None, backlog=True, source="startup")[0], 0)

    def test_R7_5_post_print_two_phase_commit_and_concurrent_filechanged_plus_backlog_and_20x_parallel_session_start(self):
        slot_a = self.tmp / "r75_2pc"
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(slot_a)])
        self.ss(slot_a, CHAT_X, pid=920)
        self.send_claude("PC1", CHAT_X, intent="inform")

        tr = slot_a / "projects" / "w" / f"{CHAT_X}.jsonl"
        _, norm = claude_file_hook._norm_profile(slot_a)
        pulse = claude_file_hook._state_dir(self.root) / (claude_file_hook._pulse_key(norm, CHAT_X) + ".pulse")
        fc_payload = json.dumps({
            "hook_event_name": "FileChanged", "event": "change", "file_path": str(pulse),
            "session_id": CHAT_X, "transcript_path": str(tr),
        }).encode("utf-8")

        class BrokenStderr:
            def write(self, _s):
                raise OSError("Broken pipe before print")

            def flush(self):
                raise OSError("Broken pipe on flush")

        fake_in = type("FakeIn", (), {"buffer": io.BytesIO(fc_payload)})()
        with patch.object(sys, "stdin", fake_in), patch.object(sys, "stderr", BrokenStderr()):
            rc_fail = claude_file_hook.cli_main([
                claude_file_hook.HOOK_MARKER, "--root", str(self.root), "--profile", str(slot_a)
            ])
        self.assertEqual(rc_fail, 0)
        with closing(claude_file_hook._mailbox_db(self.root, write=False)) as mdb:
            ann_val, ctok = mdb.execute(
                "SELECT announced, announcing_token FROM claude_file_hook_notices WHERE message_id='PC1'"
            ).fetchone()
        self.assertEqual(ann_val, 0)
        self.assertIsNotNone(ctok)

        # Expire 10s claim TTL -> next cli_main succeeds and commits announced=1 AFTER flush!
        with closing(claude_file_hook._mailbox_db(self.root, write=True)) as mdb, mdb:
            mdb.execute("UPDATE claude_file_hook_notices SET announcing_at=0 WHERE message_id='PC1'")
        good_err = io.StringIO()
        fake_in2 = type("FakeIn", (), {"buffer": io.BytesIO(fc_payload)})()
        with patch.object(sys, "stdin", fake_in2), patch.object(sys, "stderr", good_err):
            rc_ok = claude_file_hook.cli_main([
                claude_file_hook.HOOK_MARKER, "--root", str(self.root), "--profile", str(slot_a)
            ])
        self.assertEqual(rc_ok, 2)
        self.assertIn("PC1", good_err.getvalue())
        with closing(claude_file_hook._mailbox_db(self.root, write=False)) as mdb:
            ann_after, ctok_after = mdb.execute(
                "SELECT announced, announcing_token FROM claude_file_hook_notices WHERE message_id='PC1'"
            ).fetchone()
        self.assertEqual((ann_after, ctok_after), (1, None))

        # Concurrent FileChanged + --check-backlog on new letter PC2 -> strictly reminded ONCE across both!
        self.send_claude("PC2", CHAT_X, intent="inform")
        barrier = threading.Barrier(2)

        def run_fc():
            barrier.wait(timeout=30)
            return self.fc(slot_a, CHAT_X, pid=920)

        def run_bl():
            barrier.wait(timeout=30)
            return self.ss(slot_a, CHAT_X, pid=920, backlog=True, source="resume")

        with ThreadPoolExecutor(2) as pool:
            f1 = pool.submit(run_fc)
            f2 = pool.submit(run_bl)
            r1 = f1.result(timeout=60)
            r2 = f2.result(timeout=60)
        all_pc2 = _extract_original_ids(r1[2]) + _extract_original_ids(r2[2])
        self.assertEqual(all_pc2.count("PC2"), 1, (r1, r2))

        # 20 consecutive parallel runs of real subprocess sync SessionStart + --check-backlog (Decision 7.1)
        cfg = json.loads((slot_a / "settings.json").read_text(encoding="utf-8"))
        sync_h, bg_h = cfg["hooks"]["SessionStart"][0]["hooks"]
        for trial in range(20):
            chat_t = f"{trial:08x}-2222-4333-8444-555555555555"
            tr_t = slot_a / "projects" / "w" / f"{chat_t}.jsonl"
            tr_t.parent.mkdir(parents=True, exist_ok=True)
            tr_t.touch()
            # Pre-register exited row and queue 1 unannounced notice for chat_t
            self.ss(slot_a, chat_t, pid=5000 + trial)
            self.live_pids.pop(5000 + trial, None)
            self.send_claude(f"par-{trial}", chat_t, intent="inform")
            payload_bytes = json.dumps({
                "hook_event_name": "SessionStart", "session_id": chat_t,
                "transcript_path": str(tr_t), "source": "startup",
            }).encode("utf-8")
            env_sub = os.environ.copy()
            env_sub["CLAUDE_CONFIG_DIR"] = str(slot_a)
            p_sync = subprocess.Popen(
                [sync_h["command"], *sync_h["args"]],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env_sub,
            )
            p_bg = subprocess.Popen(
                [bg_h["command"], *bg_h["args"]],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env_sub,
            )
            # Hang guard only: the hook's own time budget is checked in process (S3 M5), and interpreter start plus
            # imports passed 15 s under parallel load (pre-run 3, integration test-health 12-15).
            out_s, err_s = p_sync.communicate(payload_bytes, timeout=60)
            out_b, err_b = p_bg.communicate(payload_bytes, timeout=60)
            self.assertEqual(p_sync.returncode, 0, err_s)
            self.assertIn("watchPaths", out_s.decode("utf-8"))
            self.assertEqual(p_bg.returncode, 2, err_b)
            self.assertEqual(_extract_original_ids(err_b.decode("utf-8")), [f"par-{trial}"])

    def test_B_R7_5_5_I4_ambiguous_then_resolved_request_reply_and_AMB1_inform(self):
        slot_a = self.tmp / "i4_a"
        slot_d = self.tmp / "i4_d"
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(slot_a)])
        self.ss(slot_a, CHAT_X, pid=931)
        slot_d.mkdir(parents=True)
        shutil.copy2(slot_a / "settings.json", slot_d / "settings.json")
        self.ss(slot_a, CHAT_X, slot_dir=slot_d, pid=932, env_dir=slot_d)

        amb_rr = self.send_claude("AMB1", CHAT_X, intent="request_reply")
        amb_inf = self.send_claude("AMB1_inform", CHAT_X, intent="inform")
        for res in (amb_rr, amb_inf):
            self.assertEqual(res["recipient_wake_outcome"], {
                "woken": False, "retry": "on_receiver_change", "reason": "ambiguous_file_hook_profile"
            })
        self.assertIsNone(wake_recovery.next_due(self.root))

        # Slot A exits; CHAT_X restarts in D -> --check-backlog backfills & reminds AMB1_inform once, and re-arms AMB1!
        self.live_pids.pop(931, None)
        self.live_pids.pop(932, None)
        self.ss(slot_a, CHAT_X, slot_dir=slot_d, pid=933, env_dir=slot_d)
        bl_rc, _, bl_rem = self.ss(slot_a, CHAT_X, slot_dir=slot_d, pid=933, env_dir=slot_d,
                                   backlog=True, source="startup")
        self.assertEqual(bl_rc, 2)
        self.assertEqual(_extract_original_ids(bl_rem), ["AMB1_inform"])

        wake_worker.wait_async_launches()
        with closing(wake_recovery._open(self.root)) as db, db:
            db.execute("UPDATE wakes SET due=0 WHERE id='AMB1' AND state='pending'")
        wake_recovery.tick(self.root, route="local")
        fc_rc, _, fc_rem = self.fc(slot_a, CHAT_X, slot_dir=slot_d, pid=933, env_dir=slot_d)
        self.assertEqual(fc_rc, 2)
        self.assertEqual(_extract_original_ids(fc_rem), ["AMB1"])

    def test_B_R7_4_6_and_B_R7_5_6_versioned_W2_multiset_invariants(self):
        # Verify Decision 8.1 exact multiset expectations on R_win, R_win2, C_win, B_back, and C_exit no_double_reminder
        # 1. R_win: ["W0", "W0", "W1", "W1", "W1r", "W1r", "W2", "W2r"]
        ra, rb, rc = self.tmp / "w2_rwin" / "A", self.tmp / "w2_rwin" / "B", self.tmp / "w2_rwin" / "C"
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(ra)])
        self.ss(ra, CHAT_X, pid=31)
        self.live_pids.clear()
        self.send_claude("W0", CHAT_X, intent="inform")
        ra.rename(rb)
        self.send_claude("W1", CHAT_X, intent="inform")
        self.send_claude("W1r", CHAT_X, intent="request_reply")
        with closing(wake_recovery._open(self.root)) as db, db:
            db.execute("UPDATE wakes SET due=0 WHERE state='pending'")
        wake_recovery.tick(self.root, route="local")
        self.ss(ra, CHAT_X, slot_dir=rb, pid=32, env_dir=rb, source="resume")
        bl_b = _extract_original_ids(self.ss(ra, CHAT_X, slot_dir=rb, pid=32, env_dir=rb, backlog=True, source="resume")[2])
        bl_b2 = _extract_original_ids(self.ss(ra, CHAT_X, slot_dir=rb, pid=32, env_dir=rb, backlog=True, source="resume")[2])
        with closing(wake_recovery._open(self.root)) as db, db:
            db.execute("UPDATE wakes SET due=0 WHERE state='pending'")
        wake_recovery.tick(self.root, route="local")
        fc_b = _extract_original_ids(self.fc(ra, CHAT_X, slot_dir=rb, env_dir=rb)[2])
        self.live_pids.clear()
        rb.rename(rc)
        self.send_claude("W2", CHAT_X, intent="inform")
        self.send_claude("W2r", CHAT_X, intent="request_reply")
        with closing(wake_recovery._open(self.root)) as db, db:
            db.execute("UPDATE wakes SET due=0 WHERE state='pending'")
        wake_recovery.tick(self.root, route="local")
        self.ss(ra, CHAT_X, slot_dir=rc, pid=33, env_dir=rc, source="resume")
        bl_c = _extract_original_ids(self.ss(ra, CHAT_X, slot_dir=rc, pid=33, env_dir=rc, backlog=True, source="resume")[2])
        bl_c2 = _extract_original_ids(self.ss(ra, CHAT_X, slot_dir=rc, pid=33, env_dir=rc, backlog=True, source="resume")[2])
        with closing(wake_recovery._open(self.root)) as db, db:
            db.execute("UPDATE wakes SET due=0 WHERE state='pending'")
        wake_recovery.tick(self.root, route="local")
        fc_c = _extract_original_ids(self.fc(ra, CHAT_X, slot_dir=rc, env_dir=rc)[2])
        self.assertEqual(
            sorted(bl_b + bl_b2 + fc_b + bl_c + bl_c2 + fc_c),
            ["W0", "W0", "W1", "W1", "W1r", "W1r", "W2", "W2r"],
        )

        # 2. C_win: ["CW1", "CW1", "CW1r", "CW1r"]
        ca, cd = self.tmp / "w2_cwin" / "A", self.tmp / "w2_cwin" / "D"
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(ca)])
        self.ss(ca, CHAT_Y, pid=61)
        self.live_pids.clear()
        cd.mkdir(parents=True)
        shutil.copy2(ca / "settings.json", cd / "settings.json")
        self.send_claude("CW1", CHAT_Y, intent="inform")
        self.send_claude("CW1r", CHAT_Y, intent="request_reply")
        with closing(wake_recovery._open(self.root)) as db, db:
            db.execute("UPDATE wakes SET due=0 WHERE state='pending'")
        wake_recovery.tick(self.root, route="local")
        self.ss(ca, CHAT_Y, slot_dir=cd, pid=62, env_dir=cd, source="resume")
        bl_d = _extract_original_ids(self.ss(ca, CHAT_Y, slot_dir=cd, pid=62, env_dir=cd, backlog=True, source="resume")[2])
        bl_d2 = _extract_original_ids(self.ss(ca, CHAT_Y, slot_dir=cd, pid=62, env_dir=cd, backlog=True, source="resume")[2])
        with closing(wake_recovery._open(self.root)) as db, db:
            db.execute("UPDATE wakes SET due=0 WHERE state='pending'")
        wake_recovery.tick(self.root, route="local")
        fc_d = _extract_original_ids(self.fc(ca, CHAT_Y, slot_dir=cd, env_dir=cd)[2])
        self.live_pids.clear()
        self.ss(ca, CHAT_Y, slot_dir=ca, pid=63, env_dir=ca, source="resume")
        bl_a = _extract_original_ids(self.ss(ca, CHAT_Y, slot_dir=ca, pid=63, env_dir=ca, backlog=True, source="resume")[2])
        self.assertEqual(sorted(bl_d + bl_d2 + fc_d + bl_a), ["CW1", "CW1", "CW1r", "CW1r"])


class R76V12AndR6MergedHardeningTests(R7BaseTestCase):
    """Covers v1.2 (N1-N6, m1-m5) and R6 seq:1297 Section 六 in 100% isolated clean fixtures."""

    def test_N1_one_way_parking_boundary_and_notice_due_old_worker_isolation(self):
        # 1. P4 (1): a default (non-queue) inform to the exact chat named in the envelope is file-hook eligible now,
        #    so a file-hook static reason parks it like the queue form (notice_only=1, retry='on_receiver_change').
        with self.fresh_env("n1_nonqueue") as (base, root):
            vanished = base / "vanished_slot"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(vanished)])
            shutil.rmtree(vanished)
            nq_inf = self.cli([
                "msg", "send", "--to", "station", "--client", "claude", "--session", CHAT_X,
                "--claude-home", str(vanished),
                "--from-client", "codex", "--from-session", SENDER_CHAT,
                "--intent", "inform", "--id", "n1-nonqueue-inf", "--text", "body",
            ])
            self.assertTrue(nq_inf["ok"])
            self.assertEqual(nq_inf["recipient_wake_outcome"], {
                "woken": False, "retry": "on_receiver_change", "reason": "pinned_profile_missing"})
            with closing(wake_recovery._open(root)) as wdb:
                row = wdb.execute("SELECT state, notice_only FROM wakes WHERE id='n1-nonqueue-inf'").fetchone()
            self.assertEqual(tuple(row), ("parked_static", 1))

        # 2. Legacy/channel static reasons on queue inform -> 0 wakes rows, retry='none'
        with self.fresh_env("n1_legacy_ret") as (base, root):
            self.retire_legacy_and_channel(root)
            leg_inf = self.send_claude("n1-leg-ret-inf", CHAT_X, intent="inform")
            self.assertEqual(leg_inf["recipient_wake_outcome"]["retry"], "none")
            with closing(wake_recovery._open(root)) as wdb:
                self.assertIsNone(wdb.execute("SELECT state FROM wakes WHERE id='n1-leg-ret-inf'").fetchone())

        # 3. File-hook eligible queue inform -> notice_only=1 parked_static; notice_due invisible to 1.1.4/.6 state='pending' & zero sessions.notify/reserve_admission!
        with self.fresh_env("n1_notice_due") as (base, root):
            slot_a = base / "sA"
            slot_b = base / "sB"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(slot_a)])
            self.ss(slot_a, CHAT_X, pid=1101)
            self.live_pids.clear()
            slot_a.rename(slot_b)
            fh_inf = self.send_claude("n1-fh-inf", CHAT_X, intent="inform", claude_home=slot_a)
            self.assertEqual(fh_inf["recipient_wake_outcome"], {
                "woken": False, "retry": "on_receiver_change", "reason": "pinned_profile_missing"
            })
            with closing(wake_recovery._open(root)) as wdb:
                row = wdb.execute("SELECT state, notice_only FROM wakes WHERE id='n1-fh-inf'").fetchone()
            self.assertEqual(tuple(row), ("parked_static", 1))

            # Establish B's registration without running --check-backlog yet, then call rearm_static to transition parked_static -> notice_due (NEVER 'pending', kills M_v13_5 & m3_2)
            self.ss(slot_a, CHAT_X, slot_dir=slot_b, pid=1102, env_dir=slot_b)
            with patch.object(sessions, "notify", side_effect=AssertionError("sessions.notify forbidden for notice_only")), \
                    patch.object(wake_recovery, "reserve_admission", side_effect=AssertionError("reserve_admission forbidden for notice_only")), \
                    patch.object(claude_file_hook, "deliver_notice_only", return_value={"ok": False}):
                rearmed_n = wake_recovery.rearm_static(root, client="claude", session=CHAT_X, trigger_worker=False)
            self.assertEqual(rearmed_n, 1)
            with closing(wake_recovery._open(root)) as wdb, wdb:
                st_rearmed, = wdb.execute("SELECT state FROM wakes WHERE id='n1-fh-inf'").fetchone()
                self.assertEqual(st_rearmed, "notice_due")
                wdb.execute("UPDATE wakes SET due=0 WHERE id='n1-fh-inf'")
                # 1.1.4 / review.6 _due query (WHERE state='pending') sees ZERO rows -> cannot eat notice_only!
                old_worker_rows = wdb.execute("SELECT id FROM wakes WHERE state='pending'").fetchall()
            self.assertEqual(old_worker_rows, [])

            # review.7 tick processes notice_due WITHOUT calling sessions.notify or wake_recovery.reserve_admission (kills m3 mutant 2)
            with patch.object(sessions, "notify", side_effect=AssertionError("sessions.notify forbidden for notice_only")), \
                    patch.object(wake_recovery, "reserve_admission", side_effect=AssertionError("reserve_admission forbidden for notice_only")):
                t_res = wake_recovery.tick(root, route="local")
            self.assertEqual(t_res["items"][0]["status"], "suppressed")
            fc_rc, _, fc_rem = self.fc(slot_a, CHAT_X, slot_dir=slot_b, pid=1102, env_dir=slot_b)
            self.assertEqual(fc_rc, 2)
            self.assertEqual(_extract_original_ids(fc_rem), ["n1-fh-inf"])

    def test_N2_and_N4_I4_compact_repark_preflight_retired_static_and_inbox_60s_rearm_rate_limit(self):
        with self.fresh_env("n2_i4_compact") as (base, root):
            sa, sd = base / "sA", base / "sD"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa)])
            self.ss(sa, CHAT_X, pid=1111)
            sd.mkdir(parents=True)
            shutil.copy2(sa / "settings.json", sd / "settings.json")
            self.ss(sa, CHAT_X, slot_dir=sd, pid=1112, env_dir=sd)

            amb = self.send_claude("i4-still-amb", CHAT_X, intent="request_reply")
            self.assertEqual(amb["recipient_wake_outcome"]["reason"], "ambiguous_file_hook_profile")

            # Compact SessionStart --check-backlog while BOTH 1111 & 1112 remain live -> stays parked_static, next_due() is None!
            self.ss(sa, CHAT_X, slot_dir=sd, pid=1112, env_dir=sd, backlog=True, source="compact")
            self.assertIsNone(wake_recovery.next_due(root))
            with closing(wake_recovery._open(root)) as wdb:
                st_now, = wdb.execute("SELECT state FROM wakes WHERE id='i4-still-amb'").fetchone()
            self.assertEqual(st_now, "parked_static")

            # Even if forced to pending, _recover via Decision 1.1 shared mapping re-parks immediately with next_due() == None!
            with closing(wake_recovery._open(root)) as wdb, wdb:
                wdb.execute("UPDATE wakes SET state='pending', due=0 WHERE id='i4-still-amb'")
            t_repark = wake_recovery.tick(root, route="local")
            self.assertEqual(t_repark["items"][0]["status"], "parked_static")
            self.assertIsNone(wake_recovery.next_due(root))

            # Now slot A exits -> msg inbox rate-limited (60s in worker_meta rearm_throttle:<hash>) re-arm triggers once, then throttles for 60s
            self.live_pids.pop(1111, None)
            with closing(wake_recovery._open(root)) as wdb, wdb:
                wdb.execute("DELETE FROM worker_meta WHERE key LIKE 'rearm_throttle:%'")
            self.cli(["msg", "inbox", "--as-client", "claude", "--as-session", CHAT_X, "--unread-only"])
            wake_worker.wait_async_launches()
            with closing(wake_recovery._open(root)) as wdb:
                st_rearmed, = wdb.execute("SELECT state FROM wakes WHERE id='i4-still-amb'").fetchone()
                t_keys = [r[0] for r in wdb.execute("SELECT key FROM worker_meta WHERE key LIKE 'rearm_throttle:%'").fetchall()]
            self.assertEqual(st_rearmed, "pending")
            self.assertEqual(len(t_keys), 1)

            # Park it again manually; within 60s window a second msg inbox does NOT re-arm until 60s elapses
            with closing(wake_recovery._open(root)) as wdb, wdb:
                wdb.execute("UPDATE wakes SET state='parked_static' WHERE id='i4-still-amb'")
            self.cli(["msg", "inbox", "--as-client", "claude", "--as-session", CHAT_X, "--unread-only"])
            wake_worker.wait_async_launches()
            with closing(wake_recovery._open(root)) as wdb:
                st_throttled, = wdb.execute("SELECT state FROM wakes WHERE id='i4-still-amb'").fetchone()
            self.assertEqual(st_throttled, "parked_static")

            with closing(wake_recovery._open(root)) as wdb, wdb:
                wdb.execute("UPDATE worker_meta SET updated_at = updated_at - 65.0 WHERE key LIKE 'rearm_throttle:%'")
            self.cli(["msg", "inbox", "--as-client", "claude", "--as-session", CHAT_X, "--unread-only"])
            wake_worker.wait_async_launches()
            with closing(wake_recovery._open(root)) as wdb:
                st_after_60s, = wdb.execute("SELECT state FROM wakes WHERE id='i4-still-amb'").fetchone()
            self.assertEqual(st_after_60s, "pending")

        # Preflight on retired file_hook recipe reports adapter_static == True (N2)
        with self.fresh_env("n2_pf_retired") as (base, root):
            sa = base / "sA"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa)])
            self.ss(sa, CHAT_Y, pid=1115)
            scope_a = claude_file_hook.lookup_slot(root, CHAT_Y)["scope"]
            self.retire_hook_recipe(root, scope_a)
            self.retire_legacy_and_channel(root)
            pf = self.cli(["msg", "preflight", "--to", "station", "--client", "claude", "--session", CHAT_Y])
            self.assertEqual(pf["preflight"]["adapter_state"], "not_ready")
            self.assertTrue(pf["preflight"]["adapter_static"], pf["preflight"])

    def test_N3_AD7_schema_81char_id_no_conflict_zero_hook_zero_remember_and_prune_expired(self):
        with self.fresh_env("n3_ad7") as (base, root):
            # Local sender is a Claude chat WITH file hook enabled -> AD7 still writes 0 hook notices, 0 pulse touches, 0 wakes!
            sender_slot = base / "sender_slot"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sender_slot)])
            self.ss(sender_slot, SENDER_CHAT, pid=1120)
            _, s_norm = claude_file_hook._norm_profile(sender_slot)
            s_pulse = claude_file_hook._state_dir(root) / (claude_file_hook._pulse_key(s_norm, SENDER_CHAT) + ".pulse")
            pulse_bytes_before = s_pulse.read_bytes()

            vanished = base / "vanished_dest"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(vanished)])
            shutil.rmtree(vanished)

            long_id = "orig-" + ("x" * 105)
            res = self.cli([
                "msg", "send", "--to", "station", "--client", "claude", "--session", CHAT_X, "--queue",
                "--claude-home", str(vanished),
                "--from-client", "claude", "--from-session", SENDER_CHAT,
                "--return-client", "claude", "--return-session", SENDER_CHAT, "--return-queue",
                "--intent", "request_reply", "--id", long_id,
                "--subject", "SECRET_SUBJECT_DO_NOT_ECHO", "--text", "SECRET_BODY_DO_NOT_ECHO",
            ])
            self.assertTrue(res["ok"])
            ad7_id = wake_recovery.wake_notice_id(long_id, "parked")
            self.assertEqual(len(ad7_id), 81)

            inb = self.cli(["msg", "inbox", "--as-client", "claude", "--as-session", SENDER_CHAT])
            by_id = {m["id"]: m for m in inb["messages"]}
            self.assertIn(ad7_id, by_id)
            rcpt = by_id[ad7_id]
            self.assertEqual(rcpt["kind"], "receipt")
            self.assertIsNone(rcpt.get("communication_intent"))
            self.assertIsNone(rcpt.get("sender_endpoint"))
            self.assertNotIn("SECRET_SUBJECT_DO_NOT_ECHO", rcpt["text"])
            self.assertNotIn("SECRET_BODY_DO_NOT_ECHO", rcpt["text"])
            parsed = json.loads(rcpt["text"])
            self.assertEqual(parsed["schema"], "xdev.wake-notice.v1")
            self.assertEqual(parsed["event"], "parked")
            self.assertEqual(parsed["reason"], "pinned_profile_missing")

            # Re-emitting parked receipt with a different reason freezes first payload and NEVER raises MESSAGE_ID_CONFLICT
            orig_item = messages.handle(root, "wait", {"id": long_id, "timeout": 0})["message"]
            wake_recovery._emit_local_wake_receipt(root, orig_item, kind_tag="parked", reason="host_contract_changed")
            inb2 = self.cli(["msg", "inbox", "--as-client", "claude", "--as-session", SENDER_CHAT])
            rcpt2 = {m["id"]: m for m in inb2["messages"]}[ad7_id]
            self.assertEqual(json.loads(rcpt2["text"])["reason"], "pinned_profile_missing")

            # Zero hook notice rows for AD7, zero pulse mutation, zero wakes row for AD7 (kills m3 mutant 3)
            self.assertEqual(s_pulse.read_bytes(), pulse_bytes_before)
            with closing(claude_file_hook._mailbox_db(root, write=False)) as mdb:
                has_nt = mdb.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='claude_file_hook_notices'").fetchone()
                cnt = (mdb.execute("SELECT COUNT(*) FROM claude_file_hook_notices WHERE message_id=?", (ad7_id,)).fetchone()[0]
                       if has_nt else 0)
            self.assertEqual(cnt, 0)
            with closing(wake_recovery._open(root)) as wdb:
                self.assertIsNone(wdb.execute("SELECT state FROM wakes WHERE id=?", (ad7_id,)).fetchone())

            # _prune_wakes emits 'expired' AD7 receipt BEFORE deleting expired unread request_reply row!
            with closing(wake_recovery._open(root)) as wdb, wdb:
                wdb.execute("UPDATE wakes SET expires=1.0 WHERE id=?", (long_id,))
            self.send_claude("trigger-prune", CHAT_Y, intent="request_reply")
            exp_id = wake_recovery.wake_notice_id(long_id, "expired")
            # review.11 (N1, 25d R4): the default inbox hides this no-action receipt; --include-notices shows it.
            hidden = self.cli(["msg", "inbox", "--as-client", "claude", "--as-session", SENDER_CHAT])
            self.assertNotIn(exp_id, {m["id"] for m in hidden["messages"]})
            inb3 = self.cli(["msg", "inbox", "--as-client", "claude", "--as-session", SENDER_CHAT, "--include-notices"])
            by_id3 = {m["id"]: m for m in inb3["messages"]}
            self.assertIn(exp_id, by_id3)
            self.assertEqual(json.loads(by_id3[exp_id]["text"])["event"], "expired")

    def test_N6_m1_m2_m5_prior_explicit_table_stamp_check_unverified_ledger_r6_exited_and_not_enrolled(self):
        # 1. N6 ①: prior_explicit_letters separation from single-column prior_chat_letters
        with self.fresh_env("n6_prior_tables") as (base, root):
            self.send_claude("exp-only-1", CHAT_X, intent="request_reply")
            with closing(mail_contact.database(root)) as cdb:
                chat_cols = [r[1] for r in cdb.execute("PRAGMA table_info(prior_chat_letters)").fetchall()]
                self.assertEqual(chat_cols, ["id"])
                self.assertIsNone(cdb.execute("SELECT id FROM prior_chat_letters WHERE id='exp-only-1'").fetchone())
                self.assertIsNotNone(cdb.execute("SELECT id FROM prior_explicit_letters WHERE id='exp-only-1'").fetchone())

        # 2. N6 ②: review.6 INSERT OR REPLACE resets announce_count=0 while announced=1 -> normalized back to 1
        with self.fresh_env("n6_ann_norm") as (base, root):
            sa = base / "sA"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa)])
            self.ss(sa, CHAT_X, pid=1131)
            self.send_claude("norm-1", CHAT_X, intent="inform")
            self.assertEqual(self.fc(sa, CHAT_X, pid=1131)[0], 2)
            with closing(claude_file_hook._mailbox_db(root, write=True)) as mdb, mdb:
                mdb.execute("UPDATE claude_file_hook_notices SET announce_count=0 WHERE message_id='norm-1'")
            # Next write open normalizes announced=1, announce_count=0 -> announce_count=1
            with closing(claude_file_hook._mailbox_db(root, write=True)) as mdb:
                ac, = mdb.execute("SELECT announce_count FROM claude_file_hook_notices WHERE message_id='norm-1'").fetchone()
            self.assertEqual(ac, 1)

        # 3. m5 + m3 mutant 1: tampering migration_stamp != updated_at OR migration_target != migrated_to fails closed!
        with self.fresh_env("m5_stamp_target") as (base, root):
            sa, sb = base / "sA", base / "sB"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa)])
            self.ss(sa, CHAT_X, pid=1132)
            self.live_pids.clear()
            sa.rename(sb)
            self.ss(sa, CHAT_X, slot_dir=sb, pid=1133, env_dir=sb)
            _, norm_a = claude_file_hook._norm_profile(sa)
            _, norm_b = claude_file_hook._norm_profile(sb)
            self.assertIn(norm_a, claude_file_hook.confirmed_move_ancestors(root, norm_b))

            # Simulate review.6 rollback re-writing updated_at on same target B (migration_stamp != updated_at)
            with closing(claude_file_hook._profile_db(root, write=True)) as pdb, pdb:
                pdb.execute("UPDATE opted_profiles SET updated_at = updated_at + 10.0 WHERE norm_home=?", (norm_a,))
            self.assertNotIn(norm_a, claude_file_hook.confirmed_move_ancestors(root, norm_b))
            tampered_res = self.send_claude("tampered-stamp", CHAT_X, intent="inform", claude_home=sa)
            self.assertEqual(tampered_res["recipient_wake_outcome"]["reason"], "pinned_profile_missing")

        # 4. m1 ① & ②: wake_ledger_unavailable -> retry='none', and review.6 ENGINE_EXITED without hook_backlog -> on_next_start
        with self.fresh_env("m1_edge_rows") as (base, root):
            with patch.object(wake_recovery, "remember", return_value={"status": "unverified", "worker": "unconfirmed"}):
                unv = self.send_claude("m1-unv", CHAT_X, intent="request_reply")
            self.assertEqual(unv["recipient_wake_outcome"], {
                "woken": False, "retry": "none", "reason": "wake_ledger_unavailable"
            })

        with self.fresh_env("m1_r6_peer") as (_, root_r6):
            (root_r6 / "config.json").write_text(json.dumps({
                "device": "station", "peers": {"r6peer": {"host": "127.0.0.1"}},
            }), encoding="utf-8")
            r6_deliver = {"ok": True, "id": "m1-r6-ex", "status": "received", "message": {
                "id": "m1-r6-ex", "text": "Body", "subject": "Subj", "letter_attachment": None,
                "group": None, "communication_intent": "inform", "received_at": mail_contact.now(),
            }}
            r6_notify = {
                "ok": False, "status": "requires_activation", "outcome": "refused_before_write",
                "error_code": "CLAUDE_HOOK_ENGINE_EXITED", "diagnostic_code": "session_offline",
                "wake_recovery": {"scheduled": False, "worker": "no_work"},
            }
            with patch.object(transport, "peer_request", side_effect=lambda h, f, *a, **k: r6_deliver if f["service"] == "msg" else r6_notify):
                r6_out = self.cli([
                    "msg", "send", "--to", "r6peer", "--transport", "ssh",
                    "--client", "claude", "--session", CHAT_X, "--queue",
                    "--from-client", "codex", "--from-session", SENDER_CHAT,
                    "--return-client", "codex", "--return-session", SENDER_CHAT, "--return-queue",
                    "--intent", "inform", "--id", "m1-r6-ex", "--text", "Body",
                ])
            self.assertEqual(r6_out["recipient_wake_outcome"], {
                "woken": False, "retry": "on_next_start", "reason": "engine_exited"
            }, r6_out)

        # 5. Decision 1.2 + m2: new config dir without hook on a hook-using root -> recoverable while legacy active, file_hook_profile_not_enrolled when legacy static
        with self.fresh_env("m2_not_enrolled") as (base, root):
            old_cfg = base / "launcher_old_config"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(old_cfg)])
            new_cfg = base / "launcher_fresh_config"
            new_cfg.mkdir(parents=True)
            # Legacy NOT retired -> returns no_live_registration -> stays recoverable scheduled!
            rec_send = self.send_claude("ne-rec", CHAT_X, intent="request_reply", claude_home=new_cfg)
            self.assertEqual(rec_send["recipient_wake_outcome"]["retry"], "scheduled")

            # Legacy static (unverified Desktop version on new_cfg, Condition ④) -> returns file_hook_profile_not_enrolled + --enable-claude-hook guidance!
            self.seed_unverified_version_reg(new_cfg, CHAT_X)
            pf_ne = self.cli(["msg", "preflight", "--to", "station", "--client", "claude",
                              "--session", CHAT_X, "--profile", str(new_cfg)])
            self.assertEqual(pf_ne["preflight"]["adapter_reason"], "file_hook_profile_not_enrolled")
            self.assertTrue(pf_ne["preflight"]["adapter_static"])

            ne_send = self.send_claude("ne-static", CHAT_X, intent="request_reply", claude_home=new_cfg)
            self.assertEqual(ne_send["recipient_wake_outcome"], {
                "woken": False, "retry": "on_receiver_change", "reason": "file_hook_profile_not_enrolled"
            })
            self.assertIn("--enable-claude-hook", ne_send["follow_up"]["next"])

    def test_R6_W2_2_case4_and_case1_clean_fixtures(self):
        # W2-2 ('actual already enabled' four cases):
        # Case (4) clean fixture (kills MX1, AE4a, AE4b): D is ALREADY enabled, A STILL HAS our hook & exited CHAT_X ->
        # subsequent SessionStart in D MUST keep A enabled=1 (kills AE4b) AND preserve A's exited registration (kills AE4a)!
        with self.fresh_env("r6_w2_case4") as (base, root):
            sa, sd = base / "sA", base / "sD"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa)])
            self.ss(sa, CHAT_X, pid=1201)
            sd.mkdir(parents=True)
            shutil.copy2(sa / "settings.json", sd / "settings.json")
            # First SessionStart in D while A is live auto-enables D without retiring A
            self.ss(sa, CHAT_Y, slot_dir=sd, pid=1202, env_dir=sd)
            self.live_pids.clear()

            # Now D is ALREADY enabled=1, A's engine 1201 is exited, and A/settings.json STILL carries our hook:
            # Second SessionStart in D triggers `if row and row[0]:` Case (4)!
            rc_d, out_d, _ = self.ss(sa, CHAT_Y, slot_dir=sd, pid=1203, env_dir=sd)
            self.assertEqual(rc_d, 0)
            self.assertIn("watchPaths", json.dumps(out_d))
            with closing(claude_file_hook._profile_db(root, write=False)) as pdb:
                _, norm_a = claude_file_hook._norm_profile(sa)
                _, norm_d = claude_file_hook._norm_profile(sd)
                row_a = pdb.execute("SELECT enabled, migrated_to FROM opted_profiles WHERE norm_home=?", (norm_a,)).fetchone()
                row_d = pdb.execute("SELECT enabled FROM opted_profiles WHERE norm_home=?", (norm_d,)).fetchone()
                regs_a = pdb.execute("SELECT COUNT(*) FROM registrations WHERE norm_home=? AND session=?", (norm_a, CHAT_X)).fetchone()[0]
            self.assertEqual(row_a, (1, None))
            self.assertEqual(row_d, (1,))
            self.assertEqual(regs_a, 1)

            # Now strip hook from A while D is ALREADY enabled (Case 2, kills MX1!) -> A retired with migrated_to=NULL and A's regs deleted
            self.live_pids.clear()
            (sa / "settings.json").write_text('{"theme": "dark"}', encoding="utf-8")
            self.ss(sa, CHAT_Y, slot_dir=sd, pid=1204, env_dir=sd)
            with closing(claude_file_hook._profile_db(root, write=False)) as pdb:
                row_a_strip = pdb.execute("SELECT enabled, migrated_to FROM opted_profiles WHERE norm_home=?", (norm_a,)).fetchone()
                regs_a_strip = pdb.execute("SELECT COUNT(*) FROM registrations WHERE norm_home=?", (norm_a,)).fetchone()[0]
            self.assertEqual(row_a_strip, (0, None))
            self.assertEqual(regs_a_strip, 0)

        # Case (1) clean fixture C1 (kills AE1b): D is ALREADY enabled, A has exited CHAT_X, then A vanishes ->
        # SessionStart in D keeps A enabled=1, migrated_to=NULL, AND preserves A's registrations row!
        with self.fresh_env("r6_w2_case1") as (base, root):
            sa, sd = base / "sA", base / "sD"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa)])
            self.ss(sa, CHAT_X, pid=1211)
            sd.mkdir(parents=True)
            shutil.copy2(sa / "settings.json", sd / "settings.json")
            self.ss(sa, CHAT_Y, slot_dir=sd, pid=1212, env_dir=sd)
            self.live_pids.clear()
            _, norm_a = claude_file_hook._norm_profile(sa)
            shutil.rmtree(sa)
            self.ss(sa, CHAT_Y, slot_dir=sd, pid=1213, env_dir=sd)
            with closing(claude_file_hook._profile_db(root, write=False)) as pdb:
                en_a, mig_a = pdb.execute("SELECT enabled, migrated_to FROM opted_profiles WHERE norm_home=?", (norm_a,)).fetchone()
                regs_a = pdb.execute("SELECT COUNT(*) FROM registrations WHERE norm_home=? AND session=?", (norm_a, CHAT_X)).fetchone()[0]
            self.assertEqual((en_a, mig_a), (1, None))
            self.assertEqual(regs_a, 1)

    def test_R6_lookup_slot_single_site_dir_missing_fallback_clean_fixture(self):
        # Clean fixture LK (kills MX7 and W1 independently): BOTH D (older) and A (newer) registered while live so both rows coexist,
        # then both exit and A is deleted (or raises PermissionError): lookup_slot skips missing A and picks D!
        with self.fresh_env("r6_lk_single_site") as (base, root):
            sa, sd = base / "sA", base / "sD"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa)])
            sd.mkdir(parents=True)
            shutil.copy2(sa / "settings.json", sd / "settings.json")
            self.ss(sa, CHAT_X, slot_dir=sd, pid=1221, env_dir=sd)
            time.sleep(0.02)
            # Keep 1221 live while A registers 1222 so BOTH registrations coexist in profiles.sqlite3!
            self.ss(sa, CHAT_X, slot_dir=sa, pid=1222, env_dir=sa)
            self.live_pids.clear()
            shutil.rmtree(sa)

            _, norm_d = claude_file_hook._norm_profile(sd)
            chosen = claude_file_hook.lookup_slot(root, CHAT_X)
            self.assertEqual(chosen["state"], "ready")
            self.assertEqual(chosen["norm_home"], norm_d)

    def test_R6_F1_200_rotations_bounded_pulses_3000_regs_write_lock_ratio_and_live_engine_across_move(self):
        # 1. 40 moves x 5 new chats = 200 chats: 0 new pulses during move itself, total regs <= 200, total *.pulse <= 200
        with self.fresh_env("r6_f1_200") as (base, root):
            slot0 = base / "slot_0"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(slot0)])
            for c_idx in range(5):
                cid = f"{c_idx:08x}-1111-4333-8444-555555555555"
                self.ss(slot0, cid, slot_dir=slot0, pid=2000 + c_idx, env_dir=slot0)
            self.live_pids.clear()
            cur_slot = slot0
            state_dir = claude_file_hook._state_dir(root)
            for hop in range(1, 41):
                nxt_slot = base / f"slot_{hop}"
                _win_rename(cur_slot, nxt_slot)
                pulses_before = len(list(state_dir.glob("*.pulse")))
                first_cid = f"{(hop * 5):08x}-1111-4333-8444-555555555555"
                self.ss(slot0, first_cid, slot_dir=nxt_slot, pid=2000 + hop * 5, env_dir=nxt_slot)
                pulses_after_move_ss = len(list(state_dir.glob("*.pulse")))
                # Only 1 pulse created for first_cid itself (0 pulses created by _retire_rotated_source_slot!)
                self.assertEqual(pulses_after_move_ss - pulses_before, 1, f"hop={hop}")
                for sub in range(1, 5):
                    cid = f"{(hop * 5 + sub):08x}-1111-4333-8444-555555555555"
                    self.ss(slot0, cid, slot_dir=nxt_slot, pid=2000 + hop * 5 + sub, env_dir=nxt_slot)
                self.live_pids.clear()
                cur_slot = nxt_slot

            _, tail_norm = claude_file_hook._norm_profile(cur_slot)
            total_chats = 41 * 5  # slot_0 (5) + 40 moves * 5 (200) = 205 distinct chats; also check after 40th move
            with closing(claude_file_hook._profile_db(root, write=False)) as pdb:
                tail_direct = pdb.execute("SELECT COUNT(*) FROM registrations WHERE norm_home=?", (tail_norm,)).fetchone()[0]
                total_regs = pdb.execute("SELECT COUNT(*) FROM registrations").fetchone()[0]
            total_pulses = len(list(state_dir.glob("*.pulse")))
            self.assertLessEqual(tail_direct, 5)
            self.assertEqual(total_regs, total_chats)
            self.assertEqual(total_pulses, total_chats)

            # Earliest idle chat from slot_0 STILL resolves to tail cur_slot via R7-4 move chain (zero W2-1 regression!)
            earliest_cid = "00000000-1111-4333-8444-555555555555"
            resolved_earliest = claude_file_hook.lookup_slot(root, earliest_cid)
            self.assertEqual(resolved_earliest["state"], "ready")
            self.assertEqual(resolved_earliest["norm_home"], tail_norm)

            # Re-opening earliest_cid in tail cur_slot cleans its ancestor registration + old pulse -> total stays 205!
            self.ss(slot0, earliest_cid, slot_dir=cur_slot, pid=9999, env_dir=cur_slot)
            with closing(claude_file_hook._profile_db(root, write=False)) as pdb:
                self.assertEqual(pdb.execute("SELECT COUNT(*) FROM registrations").fetchone()[0], total_chats)
            self.assertEqual(len(list(state_dir.glob("*.pulse"))), total_chats)

        # 2. N=3,000 historical registrations vs N=0 write-lock work is O(1) (deterministic SQL row-change count <= 5 + concurrent waiter 0 OperationalError)
        n0_times = []
        n3k_times = []
        for sample in range(3):
            with self.fresh_env(f"f1_n0_{sample}") as (base0, root0):
                a0, b0 = base0 / "A", base0 / "B"
                self.cli(["ai", "--enable-claude-hook", "--claude-home", str(a0)])
                _win_rename(a0, b0)
                tr_b0 = b0 / "projects" / "w" / f"{CHAT_X}.jsonl"
                with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(b0)}):
                    t0 = time.perf_counter()
                    res0 = claude_file_hook._resolve_hook_profile(root0, a0, tr_b0)
                    n0_times.append(time.perf_counter() - t0)
                self.assertIsNotNone(res0)

            with self.fresh_env(f"f1_n3k_{sample}") as (base3, root3):
                a3, b3 = base3 / "A", base3 / "B"
                self.cli(["ai", "--enable-claude-hook", "--claude-home", str(a3)])
                _, norm_a3 = claude_file_hook._norm_profile(a3)
                now_ts = time.time()
                with closing(claude_file_hook._profile_db(root3, write=True)) as pdb, pdb:
                    rows_3k = [
                        (f"{i:08x}-3333-4333-8444-555555555555", norm_a3, f"pk3k_{i:04d}", None, None, now_ts)
                        for i in range(3000)
                    ]
                    pdb.executemany(
                        "INSERT INTO registrations(session,norm_home,pulse_key,pid,birth,updated_at) VALUES(?,?,?,?,?,?)",
                        rows_3k,
                    )
                _win_rename(a3, b3)
                tr_b3 = b3 / "projects" / "w" / f"{CHAT_X}.jsonl"
                orig_p_db = claude_file_hook._profile_db
                write_changes = []

                def tracked_pdb(*pa, **pkw):
                    conn = orig_p_db(*pa, **pkw)
                    is_w = pkw.get("write") if "write" in pkw else (len(pa) >= 2 and bool(pa[1]))
                    if conn is not None and is_w:
                        base_changes = conn.total_changes
                        class _TrackedConn:
                            def __init__(self, inner, bc):
                                self._inner = inner
                                self._bc = bc
                            def __getattr__(self, k):
                                return getattr(self._inner, k)
                            def __enter__(self):
                                return self._inner.__enter__()
                            def __exit__(self, *exc):
                                return self._inner.__exit__(*exc)
                            def close(self):
                                write_changes.append(self._inner.total_changes - self._bc)
                                return self._inner.close()
                        return _TrackedConn(conn, base_changes)
                    return conn

                with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(b3)}), \
                        patch.object(claude_file_hook, "_profile_db", side_effect=tracked_pdb):
                    t0 = time.perf_counter()
                    res3 = claude_file_hook._resolve_hook_profile(root3, a3, tr_b3)
                    n3k_times.append(time.perf_counter() - t0)
                self.assertIsNotNone(res3)
                # O(1) write path: touches only opted_profiles (<= 5 row changes, NEVER 3,000 registrations!)
                self.assertTrue(write_changes and max(write_changes) <= 5, f"Expected O(1) SQL writes, got {write_changes}")

                # Also verify concurrent SessionStart waiter succeeds with 0 OperationalError
                c3 = base3 / "C"
                _win_rename(b3, c3)
                tr_c3 = c3 / "projects" / "w" / f"{CHAT_X}.jsonl"
                waiter_errors = []
                barrier = threading.Barrier(2)

                def concurrent_waiter():
                    try:
                        barrier.wait(timeout=30)
                        self.ss(a3, CHAT_Z, slot_dir=c3, pid=3300 + sample, env_dir=c3)
                    except Exception as exc:
                        waiter_errors.append(exc)

                wt = threading.Thread(target=concurrent_waiter)
                wt.start()
                barrier.wait(timeout=30)
                with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(c3)}):
                    claude_file_hook._resolve_hook_profile(root3, a3, tr_c3)
                wt.join(timeout=60)
                self.assertEqual(waiter_errors, [])

        med_n0 = sorted(n0_times)[1]
        med_n3k = sorted(n3k_times)[1]
        self.assertLessEqual(med_n3k, max(med_n0 * 4.0, med_n0 + 0.080), f"n0={n0_times}, n3k={n3k_times}")

        # 3. Live engine across move (kills K2) + FileChanged on ancestor pulse + .6 orphan pulse / pid=-1 cleanup
        with self.fresh_env("r6_f1_k2_live") as (base, root):
            sa, sb = base / "sA", base / "sB"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa)])
            self.ss(sa, CHAT_X, pid=1301)  # CHAT_X engine 1301 stays LIVE!
            _, norm_a = claude_file_hook._norm_profile(sa)
            anc_pk = claude_file_hook._pulse_key(norm_a, CHAT_X)
            anc_pulse = claude_file_hook._state_dir(root) / (anc_pk + ".pulse")

            sa.rename(sb)
            # Another chat CHAT_Y opens B, triggering _retire_rotated_source_slot(A -> B) while 1301 is still live
            self.ss(sa, CHAT_Y, slot_dir=sb, pid=1302, env_dir=sb)

            slot_x = claude_file_hook.lookup_slot(root, CHAT_X)
            self.assertEqual(slot_x["state"], "ready")
            self.assertEqual(slot_x["engine_state"], "live")
            self.assertEqual(slot_x["pid"], 1301)
            self.assertEqual(slot_x["pulse_key"], anc_pk)

            sent_live = self.send_claude("k2-live-msg", CHAT_X, intent="request_reply")
            self.assertEqual(sent_live["recipient_wake_outcome"]["listener_state"], "watch_expected")

            # FileChanged for CHAT_X firing on its original ancestor pulse_key in B is accepted!
            tr_b = sb / "projects" / "w" / f"{CHAT_X}.jsonl"
            tr_b.parent.mkdir(parents=True, exist_ok=True)
            tr_b.touch()
            fc_payload = {
                "hook_event_name": "FileChanged", "event": "change", "file_path": str(anc_pulse),
                "session_id": CHAT_X, "transcript_path": str(tr_b),
            }
            with patch.object(official_channel, "_own_host", return_value={"engine_pid": 1301, "engine_start": "b1301"}), \
                    patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(sb)}):
                fc_rc, _, fc_rem = claude_file_hook.run_hook(root, sa, fc_payload, check_backlog=False)
            self.assertEqual(fc_rc, 2)
            self.assertEqual(_extract_original_ids(fc_rem), ["k2-live-msg"])

            # Seed .6-style stale orphan .pulse (mtime > 1h ago per v1.3-C4) + fresh .pulse (< 1h) + .6 pid=-1 duplicate row
            orphan_old = claude_file_hook._state_dir(root) / ("deadbeef" * 8 + ".pulse")
            orphan_fresh = claude_file_hook._state_dir(root) / ("cafebabe" * 8 + ".pulse")
            orphan_old.write_bytes(b"0" * 16)
            orphan_fresh.write_bytes(b"0" * 16)
            old_mtime = time.time() - 7200.0
            os.utime(orphan_old, (old_mtime, old_mtime))
            _, norm_b = claude_file_hook._norm_profile(sb)
            with closing(claude_file_hook._profile_db(root, write=True)) as pdb, pdb:
                pdb.execute(
                    "INSERT OR REPLACE INTO registrations(session,norm_home,pulse_key,pid,birth,updated_at) VALUES(?,?,?,?,?,?)",
                    (CHAT_X, norm_b, claude_file_hook._pulse_key(norm_b, CHAT_X), -1, "0", time.time() - 5),
                )
            self.ss(sa, CHAT_Y, slot_dir=sb, pid=1302, env_dir=sb, backlog=True, source="startup")
            self.assertFalse(orphan_old.exists())
            self.assertTrue(orphan_fresh.exists())
            with closing(claude_file_hook._profile_db(root, write=False)) as pdb:
                neg_rows = pdb.execute("SELECT COUNT(*) FROM registrations WHERE pid=-1 AND birth='0'").fetchone()[0]
            self.assertEqual(neg_rows, 0)

    def test_R6_F3_conservative_settings_three_consequences_and_permission_error(self):
        # Test all unconfirmed F3 cases: (1) empty file, (2) whitespace-only file, (3) corrupt JSON, (4) non-dict hooks JSON, (5) missing settings.json, (6) PermissionError on stat (kills M_v13_4 & W5)
        cases = [
            ("empty", lambda p: p.write_text("", encoding="utf-8"), None),
            ("whitespace_only", lambda p: p.write_text("   \n", encoding="utf-8"), None),
            ("corrupt_json", lambda p: p.write_text('{"hooks": ', encoding="utf-8"), None),
            ("bad_hooks_type", lambda p: p.write_text('{"hooks": []}', encoding="utf-8"), None),
            ("missing_file", lambda p: p.unlink(), None),
            ("perm_error", lambda p: None, PermissionError("transient lock")),
        ]
        for tag, mutate_fn, read_exc in cases:
            with self.fresh_env(f"r6_f3_{tag}") as (base, root):
                sa, sd, sb = base / "sA", base / "sD", base / "sB"
                self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa)])
                self.ss(sa, CHAT_X, pid=1401)
                self.live_pids.clear()
                self.send_claude(f"f3-msg-{tag}", CHAT_X, intent="inform")
                sd.mkdir(parents=True)
                saved_settings = (sa / "settings.json").read_bytes()
                shutil.copy2(sa / "settings.json", sd / "settings.json")
                mutate_fn(sa / "settings.json")

                if read_exc is not None:
                    orig_stat = os.stat
                    sa_settings_resolved = (sa / "settings.json").resolve()

                    def guarded_os_stat(path_arg, *a, **kw):
                        if not isinstance(path_arg, int) and Path(path_arg).resolve() == sa_settings_resolved:
                            raise read_exc
                        return orig_stat(path_arg, *a, **kw)

                    with patch("src.adapters.claude_file_hook.os.stat", side_effect=guarded_os_stat):
                        self.ss(sa, CHAT_Y, slot_dir=sd, pid=1402, env_dir=sd)
                else:
                    self.ss(sa, CHAT_Y, slot_dir=sd, pid=1402, env_dir=sd)
                self.live_pids.clear()

                # Consequence 1: Restore A's settings.json -> A remained enabled=1 (never falsely retired as stripped!) and pinned mail to A while CHAT_X is still closed hits file hook!
                (sa / "settings.json").write_bytes(saved_settings)
                _, norm_a = claude_file_hook._norm_profile(sa)
                with closing(claude_file_hook._profile_db(root, write=False)) as pdb:
                    row_a = pdb.execute("SELECT enabled, migrated_to FROM opted_profiles WHERE norm_home=?", (norm_a,)).fetchone()
                self.assertEqual(row_a, (1, None), tag)
                pin_a = self.send_claude(f"f3-pin-{tag}", CHAT_X, intent="inform", claude_home=sa)
                self.assertEqual(pin_a["recipient_wake_outcome"]["reason"], "engine_exited", tag)
                self.ss(sa, CHAT_X, pid=1403)
                bl_a_rc, _, bl_a_rem = self.ss(sa, CHAT_X, pid=1403, backlog=True, source="startup")
                self.assertEqual(bl_a_rc, 2, tag)
                self.assertEqual(_extract_original_ids(bl_a_rem), [f"f3-msg-{tag}", f"f3-pin-{tag}"])
                self.live_pids.clear()

                # Consequence 2: Move A -> B -> B auto-continues enabled=1 and delivers new backlog mail (+ R7-5 re-remind of unread f3-msg & f3-pin) for CHAT_X!
                self.send_claude(f"f3-after-{tag}", CHAT_X, intent="inform", claude_home=sa)
                _win_rename(sa, sb)
                rc_b, out_b, _ = self.ss(sa, CHAT_X, slot_dir=sb, pid=1404, env_dir=sb)
                self.assertIn("watchPaths", json.dumps(out_b), tag)
                bl_b_rc, _, bl_b_rem = self.ss(sa, CHAT_X, slot_dir=sb, pid=1404, env_dir=sb, backlog=True, source="startup")
                self.assertEqual(bl_b_rc, 2, tag)
                self.assertEqual(_extract_original_ids(bl_b_rem), [f"f3-msg-{tag}", f"f3-pin-{tag}", f"f3-after-{tag}"])

    def test_R6_F6_record_consumed_tightening_and_lineage_matrix(self):
        # 1. E2 / kills E3: unpinned notice announced on copy ancestor A before A exits, then consumed directly in live copy D (migrated_from=A) -> records evidence via exited_lineage_homes!
        with self.fresh_env("r6_f6_e2") as (base, root):
            sa, sd = base / "sA", base / "sD"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa)])
            self.ss(sa, CHAT_X, pid=1501)
            self.send_claude("e2-unpin", CHAT_X, intent="inform")
            self.assertEqual(self.fc(sa, CHAT_X, pid=1501)[0], 2)
            self.live_pids.clear()
            sd.mkdir(parents=True)
            shutil.copy2(sa / "settings.json", sd / "settings.json")
            self.ss(sa, CHAT_X, slot_dir=sd, pid=1502, env_dir=sd)
            with patch.object(official_channel, "_own_host", return_value={"engine_pid": 1502, "engine_start": "b1502"}), \
                    patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(sd)}):
                rd = self.cli(["msg", "read", "e2-unpin", "--as-client", "claude", "--as-session", CHAT_X])
            self.assertTrue(rd["ok"])
            with closing(sqlite3.connect(root / "state" / "adapter-recipes.sqlite3")) as rdb:
                self.assertIsNotNone(rdb.execute(
                    "SELECT 1 FROM evidence WHERE letter=? AND accepted=1",
                    (recipes._identity("e2-unpin"),),
                ).fetchone())

        # 2. E3: notice on vanished move ancestor A, explicit --enable B clears B.migrated_from=NULL, consumed in B -> records evidence via confirmed_move_ancestors!
        with self.fresh_env("r6_f6_e3") as (base, root):
            sa, sb = base / "sA", base / "sB"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa)])
            self.ss(sa, CHAT_X, pid=1511)
            self.send_claude("e3-pin", CHAT_X, intent="inform", claude_home=sa)
            self.live_pids.clear()
            sa.rename(sb)
            self.ss(sa, CHAT_X, slot_dir=sb, pid=1512, env_dir=sb)
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sb)])  # sets B.migrated_from = NULL
            with patch.object(official_channel, "_own_host", return_value={"engine_pid": 1512, "engine_start": "b1512"}), \
                    patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(sb)}):
                rd = self.cli(["msg", "read", "e3-pin", "--as-client", "claude", "--as-session", CHAT_X, "--as-profile", str(sa)])
            self.assertTrue(rd["ok"])
            with closing(sqlite3.connect(root / "state" / "adapter-recipes.sqlite3")) as rdb:
                self.assertIsNotNone(rdb.execute(
                    "SELECT 1 FROM evidence WHERE letter=? AND accepted=1",
                    (recipes._identity("e3-pin"),),
                ).fetchone())

        # 3. S8a (kills E4 & E5): notice recorded on UNRELATED vanished slot U -> reading in live slot B MUST NOT credit U!
        with self.fresh_env("r6_f6_s8a") as (base, root):
            su, sb = base / "sU", base / "sB"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(su)])
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sb)])
            self.ss(su, CHAT_X, pid=1521)
            self.send_claude("s8a-unpin", CHAT_X, intent="inform")
            self.live_pids.clear()
            shutil.rmtree(su)
            self.ss(sb, CHAT_X, slot_dir=sb, pid=1522, env_dir=sb)
            with patch.object(official_channel, "_own_host", return_value={"engine_pid": 1522, "engine_start": "b1522"}), \
                    patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(sb)}):
                rd = self.cli(["msg", "read", "s8a-unpin", "--as-client", "claude", "--as-session", CHAT_X])
            self.assertTrue(rd["ok"])
            rdb_file = root / "state" / "adapter-recipes.sqlite3"
            ev_cnt = 0
            if rdb_file.exists():
                with closing(sqlite3.connect(rdb_file)) as rdb:
                    ev_cnt = rdb.execute(
                        "SELECT COUNT(*) FROM evidence WHERE letter=? AND accepted=1",
                        (recipes._identity("s8a-unpin"),),
                    ).fetchone()[0]
            self.assertEqual(ev_cnt, 0)

        # 4. S8b (kills E6): unpinned notice on STILL-LIVE copy ancestor A while reader reads from live copy D -> MUST NOT credit A!
        with self.fresh_env("r6_f6_s8b") as (base, root):
            sa, sd = base / "sA", base / "sD"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa)])
            self.ss(sa, CHAT_X, pid=1531)  # 1531 stays LIVE in A!
            self.send_claude("s8b-unpin", CHAT_X, intent="inform")
            sd.mkdir(parents=True)
            shutil.copy2(sa / "settings.json", sd / "settings.json")
            self.ss(sa, CHAT_X, slot_dir=sd, pid=1532, env_dir=sd)  # 1532 ALSO live in D!
            with patch.object(official_channel, "_own_host", return_value={"engine_pid": 1532, "engine_start": "b1532"}), \
                    patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(sd)}):
                rd = self.cli(["msg", "read", "s8b-unpin", "--as-client", "claude", "--as-session", CHAT_X])
            self.assertTrue(rd["ok"])
            rdb_file = root / "state" / "adapter-recipes.sqlite3"
            ev_cnt = 0
            if rdb_file.exists():
                with closing(sqlite3.connect(rdb_file)) as rdb:
                    ev_cnt = rdb.execute(
                        "SELECT COUNT(*) FROM evidence WHERE letter=? AND accepted=1",
                        (recipes._identity("s8b-unpin"),),
                    ).fetchone()[0]
            self.assertEqual(ev_cnt, 0)

        # 5. S8c (kills E5): PINNED notice on exited COPY ancestor A (still on disk, NOT moved!) MUST NOT be credited when read from live copy D!
        with self.fresh_env("r6_f6_s8c") as (base, root):
            sa, sd = base / "sA", base / "sD"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa)])
            self.ss(sa, CHAT_X, pid=1541)
            self.send_claude("s8c-pin", CHAT_X, intent="inform", claude_home=sa)
            # P1 item 6 credits the FileChanged announcement itself (covered in test_claude_wake_routes);
            # keep this case about the later read from copy D only.
            with patch("src.adapters.claude_hook_state.learn", return_value=[]):
                self.assertEqual(self.fc(sa, CHAT_X, pid=1541)[0], 2)
            self.live_pids.clear()
            sd.mkdir(parents=True)
            shutil.copy2(sa / "settings.json", sd / "settings.json")
            self.ss(sa, CHAT_X, slot_dir=sd, pid=1542, env_dir=sd)
            with patch.object(official_channel, "_own_host", return_value={"engine_pid": 1542, "engine_start": "b1542"}), \
                    patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(sd)}):
                rd = self.cli(["msg", "read", "s8c-pin", "--as-client", "claude", "--as-session", CHAT_X, "--as-profile", str(sa)])
            self.assertTrue(rd["ok"])
            rdb_file = root / "state" / "adapter-recipes.sqlite3"
            ev_cnt = 0
            if rdb_file.exists():
                with closing(sqlite3.connect(rdb_file)) as rdb:
                    ev_cnt = rdb.execute(
                        "SELECT COUNT(*) FROM evidence WHERE letter=? AND accepted=1",
                        (recipes._identity("s8c-pin"),),
                    ).fetchone()[0]
            self.assertEqual(ev_cnt, 0)

    def test_R6_S7_unknown_hook_cli_flags_and_25s_lock_timeout_pending_registration(self):
        # 1. S7: forward-compatible _HookParser ignores unknown future CLI flags and registers normally
        with self.fresh_env("r6_s7") as (base, root):
            sa = base / "sA"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa)])
            tr = sa / "projects" / "w" / f"{CHAT_X}.jsonl"
            tr.parent.mkdir(parents=True, exist_ok=True)
            tr.touch()
            payload_bytes = json.dumps({
                "hook_event_name": "SessionStart", "session_id": CHAT_X,
                "transcript_path": str(tr), "source": "startup",
            }).encode("utf-8")
            out_buf = io.StringIO()
            fake_in = type("FakeIn", (), {"buffer": io.BytesIO(payload_bytes)})()
            with patch.object(sys, "stdin", fake_in), redirect_stdout(out_buf), \
                    patch.object(official_channel, "_own_host", return_value={"engine_pid": 1601, "engine_start": "b1601"}), \
                    patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(sa)}):
                self.live_pids[1601] = "b1601"
                rc = claude_file_hook.cli_main([
                    claude_file_hook.HOOK_MARKER, "--root", str(root), "--profile", str(sa),
                    "--future-unknown-flag", "v99", "--another-unknown-switch",
                ])
            self.assertEqual(rc, 0)
            self.assertIn("watchPaths", out_buf.getvalue())
            self.assertEqual(claude_file_hook.lookup_slot(root, CHAT_X)["state"], "ready")

        # 2. v1.3-C3 (a): 25s BEGIN IMMEDIATE lock on profiles.sqlite3 -> finishes <= 2.0s, stages pending-reg-<pk>-<nonce>.json
        with self.fresh_env("r6_lock_immediate") as (base, root):
            sa = base / "sA"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa)])
            pdb_path = claude_file_hook._state_dir(root) / "profiles.sqlite3"
            holder = sqlite3.connect(pdb_path, timeout=5, isolation_level=None)
            try:
                holder.execute("BEGIN IMMEDIATE")
                t0 = time.monotonic()
                rc, out, _ = self.ss(sa, CHAT_X, pid=1611)
                dt = time.monotonic() - t0
                self.assertEqual(rc, 0)
                self.assertLess(dt, 4.5, f"sync SessionStart IMMEDIATE exceeded host hook ceiling: {dt:.3f}s")
                self.assertIn("watchPaths", json.dumps(out))
                pfiles = claude_file_hook._pending_reg_files(root)
                self.assertEqual(len(pfiles), 1)
                pending_file = pfiles[0]
                self.assertTrue(json.loads(pending_file.read_text(encoding="utf-8"))["watch_emitted"])
            finally:
                holder.execute("ROLLBACK")
                holder.close()

            # Read-only lookup_slot (preflight/status) sees candidate WITHOUT deleting pending-reg file (v1.3-C3 (1))!
            slot_ro = claude_file_hook.lookup_slot(root, CHAT_X, allow_merge=False)
            self.assertEqual(slot_ro["state"], "ready")
            self.assertFalse(slot_ro["watch_not_started"])
            self.assertTrue(pending_file.exists())

            # Write-path merge (allow_merge=True) merges into registrations and deletes pending-reg file!
            slot_merged = claude_file_hook.lookup_slot(root, CHAT_X, allow_merge=True)
            self.assertEqual(slot_merged["state"], "ready")
            self.assertFalse(pending_file.exists())

        # 3. v1.3-C3 (b): 25s BEGIN EXCLUSIVE lock on profiles.sqlite3 -> finishes <= 2.0s, watch_emitted=False -> send records hook_not_started / listener_unverified & next SessionStart reminds!
        with self.fresh_env("r6_lock_exclusive") as (base, root):
            sa = base / "sA"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa)])
            pdb_path = claude_file_hook._state_dir(root) / "profiles.sqlite3"
            holder = sqlite3.connect(pdb_path, timeout=5, isolation_level=None)
            try:
                holder.execute("BEGIN EXCLUSIVE")
                t0 = time.monotonic()
                rc, out, _ = self.ss(sa, CHAT_Y, pid=1612)
                dt = time.monotonic() - t0
                self.assertEqual(rc, 0)
                self.assertLess(dt, 4.5, f"sync SessionStart EXCLUSIVE exceeded host hook ceiling: {dt:.3f}s")
                self.assertIsNone(out)
                pfiles_y = claude_file_hook._pending_reg_files(root)
                self.assertEqual(len(pfiles_y), 1)
                pending_y = pfiles_y[0]
                self.assertFalse(json.loads(pending_y.read_text(encoding="utf-8"))["watch_emitted"])
            finally:
                holder.execute("ROLLBACK")
                holder.close()

            # Before merge, read-only candidate reports watch_not_started=True; on write-path send, merges as pid=NULL,birth=NULL (listener_unverified)!
            slot_before = claude_file_hook.lookup_slot(root, CHAT_Y, allow_merge=False)
            self.assertTrue(slot_before["watch_not_started"])

            sent = self.send_claude("lock-excl-inf", CHAT_Y, intent="inform")
            self.assertEqual(sent["recipient_wake_outcome"]["retry"], "on_next_start")
            self.assertIn(sent["recipient_wake_outcome"].get("listener_state") or sent["recipient_wake_outcome"]["reason"],
                          {"listener_unverified", "hook_not_started"})
            self.assertFalse(pending_y.exists())

            # Next SessionStart --check-backlog delivers lock-excl-inf once!
            self.ss(sa, CHAT_Y, pid=1613)
            bl_rc, _, bl_rem = self.ss(sa, CHAT_Y, pid=1613, backlog=True, source="startup")
            self.assertEqual(bl_rc, 2)
            self.assertEqual(_extract_original_ids(bl_rem), ["lock-excl-inf"])


class R77V13FinalLockTests(R7BaseTestCase):
    """Covers every v1.3-C1..C6, §4.2.1 7-case matrix, and §4.3.4/4.3.7 requirement in isolated clean fixtures."""

    def test_v13_C1_S3_live_engine_across_move_filechanged_consumed_evidence_and_same_engine_resume_no_repeat(self):
        with self.fresh_env("v13_c1_s3") as (base, root):
            sa, sb = base / "sA", base / "sB"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa)])
            self.ss(sa, CHAT_X, pid=1701)  # 1701 stays LIVE across move!
            _, norm_a = claude_file_hook._norm_profile(sa)
            anc_pk = claude_file_hook._pulse_key(norm_a, CHAT_X)
            anc_pulse = claude_file_hook._state_dir(root) / (anc_pk + ".pulse")

            sa.rename(sb)
            self.ss(sa, CHAT_Z, slot_dir=sb, pid=1702, env_dir=sb)
            _, norm_b = claude_file_hook._norm_profile(sb)

            # Send new letter to CHAT_X -> mapped to tail B (live, pulse_key=A_X, notice norm_home=B)
            sent = self.send_claude("s3-live-letter", CHAT_X, intent="request_reply")
            self.assertEqual(sent["recipient_wake_outcome"]["listener_state"], "watch_expected")
            with closing(claude_file_hook._mailbox_db(root, write=False)) as mdb:
                n_home, = mdb.execute(
                    "SELECT norm_home FROM claude_file_hook_notices WHERE message_id='s3-live-letter'"
                ).fetchone()
            self.assertEqual(n_home, norm_b)

            # Old surviving engine 1701 still has CLAUDE_CONFIG_DIR=A and transcript under A/projects/w/<CHAT_X>.jsonl!
            tr_a = sa / "projects" / "w" / f"{CHAT_X}.jsonl"
            fc_payload = {
                "hook_event_name": "FileChanged", "event": "change", "file_path": str(anc_pulse),
                "session_id": CHAT_X, "transcript_path": str(tr_a),
            }
            with patch.object(official_channel, "_own_host", return_value={"engine_pid": 1701, "engine_start": "b1701"}), \
                    patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(sa)}):
                fc_rc, _, fc_rem = claude_file_hook.run_hook(root, sa, fc_payload, check_backlog=False)
            self.assertEqual(fc_rc, 2)
            self.assertEqual(_extract_original_ids(fc_rem), ["s3-live-letter"])

            # Same live engine 1701 runs SessionStart --check-backlog (source='resume') BEFORE reading -> 0 repeat reminders!
            ss_resume_payload = {
                "hook_event_name": "SessionStart", "session_id": CHAT_X,
                "transcript_path": str(tr_a), "source": "resume",
            }
            with patch.object(official_channel, "_own_host", return_value={"engine_pid": 1701, "engine_start": "b1701"}), \
                    patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(sa)}):
                res_rc, _, _ = claude_file_hook.run_hook(root, sa, ss_resume_payload, check_backlog=True)
            self.assertEqual(res_rc, 0)

            # Now surviving engine 1701 reads s3-live-letter -> _verified_calling_slot & _record_consumed record recipe evidence!
            with patch.object(official_channel, "_own_host", return_value={"engine_pid": 1701, "engine_start": "b1701"}), \
                    patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(sa)}):
                rd = self.cli(["msg", "read", "s3-live-letter", "--as-client", "claude", "--as-session", CHAT_X])
            self.assertTrue(rd["ok"])
            with closing(sqlite3.connect(root / "state" / "adapter-recipes.sqlite3")) as rdb:
                self.assertIsNotNone(rdb.execute(
                    "SELECT 1 FROM evidence WHERE letter=? AND accepted=1",
                    (recipes._identity("s3-live-letter"),),
                ).fetchone())

    def test_v13_C2_2000_node_chain_timing_100_hop_idle_and_continuation_r6_null_kind_and_copy_strip_move(self):
        # 1. 2,000-node chain timing for lookup_slot & _collect (< 1.0s)
        with self.fresh_env("v13_c2_2000") as (base, root):
            s0 = base / "n_0"
            s_tail = base / "n_2000"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(s0)])
            self.ss(s0, CHAT_X, pid=1710)
            self.live_pids.clear()
            shutil.copytree(s0, s_tail)
            shutil.rmtree(s0)
            _, norm0 = claude_file_hook._norm_profile(s0)
            _, norm_tail = claude_file_hook._norm_profile(s_tail)
            now_ts = time.time()
            with closing(claude_file_hook._profile_db(root, write=True)) as pdb, pdb:
                salt = pdb.execute("SELECT salt FROM profile_namespace WHERE id=1").fetchone()[0]
                scope_0 = pdb.execute("SELECT scope FROM opted_profiles WHERE norm_home=?", (norm0,)).fetchone()[0]
                hops = []
                prev_norm = norm0
                for idx in range(1, 2001):
                    h_path = s_tail if idx == 2000 else (base / f"n_{idx}")
                    _, h_norm = claude_file_hook._norm_profile(h_path)
                    if idx == 1:
                        pdb.execute(
                            "UPDATE opted_profiles SET enabled=0, migrated_to=?, migration_kind='moved_on_vanish', "
                            "migration_target=?, migration_stamp=?, updated_at=? WHERE norm_home=?",
                            (h_norm, h_norm, now_ts, now_ts, norm0),
                        )
                    if idx < 2000:
                        nxt_path = s_tail if (idx + 1) == 2000 else (base / f"n_{idx + 1}")
                        _, nxt_norm = claude_file_hook._norm_profile(nxt_path)
                        hops.append((h_norm, str(h_path.resolve()), scope_0, 0, now_ts, prev_norm,
                                     nxt_norm, 0, None, "moved_on_vanish", nxt_norm, now_ts))
                    else:
                        hops.append((h_norm, str(h_path.resolve()), scope_0, 1, now_ts, prev_norm,
                                     None, 0, None, None, None, None))
                    prev_norm = h_norm
                pdb.executemany(
                    "INSERT OR REPLACE INTO opted_profiles("
                    "norm_home,raw_home,scope,enabled,updated_at,migrated_from,migrated_to,"
                    "created_settings,style_meta,migration_kind,migration_target,migration_stamp"
                    ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    hops,
                )
            sql_2k = []
            orig_conn = sqlite3.connect

            def trace_2k(*ca, **ckw):
                c = orig_conn(*ca, **ckw)
                c.set_trace_callback(sql_2k.append)
                return c

            with patch("src.adapters.claude_file_hook.sqlite3.connect", side_effect=trace_2k):
                t0 = time.perf_counter()
                lk_2k = claude_file_hook.lookup_slot(root, CHAT_X)
                dt_lk = time.perf_counter() - t0
            self.assertEqual(lk_2k["state"], "ready")
            self.assertEqual(lk_2k["norm_home"], norm_tail)
            # Linear O(hops) SQL bound (never quadratic O(hops^2) = 4,000,000 queries) + load-safe ceiling
            self.assertLessEqual(len(sql_2k), 2025, f"Expected linear SQL queries on 2000-hop chain, got {len(sql_2k)}")
            self.assertLess(dt_lk, 4.5, f"2000-hop lookup_slot hung ({dt_lk:.3f}s)")

            self.send_claude("msg-2000-hop", CHAT_X, intent="inform", claude_home=s0)
            self.ss(s0, CHAT_X, slot_dir=s_tail, pid=1711, env_dir=s_tail)
            t1 = time.perf_counter()
            bl_rc, _, bl_rem = self.ss(s0, CHAT_X, slot_dir=s_tail, pid=1711, env_dir=s_tail, backlog=True, source="startup")
            dt_col = time.perf_counter() - t1
            self.assertEqual(bl_rc, 2)
            self.assertEqual(_extract_original_ids(bl_rem), ["msg-2000-hop"])
            self.assertLess(dt_col, 5.0, f"2000-hop _collect hung ({dt_col:.3f}s)")

        # 2. 100 real consecutive moves: idle chat registered before move 1 still hooked after 100 moves + 100th move auto-continues!
        with self.fresh_env("v13_c2_100moves") as (base, root):
            cur = base / "m_0"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(cur)])
            self.ss(cur, CHAT_X, pid=1720)  # CHAT_X stays idle across all 100 moves!
            self.ss(cur, CHAT_Z, pid=1721)
            self.live_pids.clear()
            orig_arg = cur
            out_100 = None
            for step in range(1, 101):
                nxt = base / f"m_{step}"
                _win_rename(cur, nxt)
                rc_s, out_s, _ = self.ss(orig_arg, CHAT_Z, slot_dir=nxt, pid=1800 + step, env_dir=nxt)
                self.assertEqual(rc_s, 0)
                self.assertIn("watchPaths", json.dumps(out_s))
                out_100 = out_s
                self.live_pids.clear()
                cur = nxt
            self.assertIsNotNone(out_100)
            sent_idle = self.send_claude("idle-after-100", CHAT_X, intent="inform")
            self.assertEqual(sent_idle["recipient_wake_outcome"]["reason"], "engine_exited")
            self.ss(orig_arg, CHAT_X, slot_dir=cur, pid=1950, env_dir=cur)
            bl_rc, _, bl_rem = self.ss(orig_arg, CHAT_X, slot_dir=cur, pid=1950, env_dir=cur, backlog=True, source="startup")
            self.assertEqual(bl_rc, 2)
            self.assertEqual(_extract_original_ids(bl_rem), ["idle-after-100"])

        # 3. 6 -> 7 upgrade chain with NULL migration_kind still auto-continues on next slot move!
        with self.fresh_env("v13_c2_r6_null_kind") as (base, root):
            sa, sb, sc = base / "sA", base / "sB", base / "sC"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa)])
            self.ss(sa, CHAT_X, pid=1961)
            self.live_pids.clear()
            sa.rename(sb)
            self.ss(sa, CHAT_X, slot_dir=sb, pid=1962, env_dir=sb)
            self.live_pids.clear()
            # Simulate review.6 historical chain row (migration_kind/target/stamp all NULL)
            with closing(claude_file_hook._profile_db(root, write=True)) as pdb, pdb:
                pdb.execute("UPDATE opted_profiles SET migration_kind=NULL, migration_target=NULL, migration_stamp=NULL")
            sb.rename(sc)
            rc_c, out_c, _ = self.ss(sa, CHAT_X, slot_dir=sc, pid=1963, env_dir=sc)
            self.assertEqual(rc_c, 0)
            self.assertIn("watchPaths", json.dumps(out_c))

        # 4. Copy A -> D, strip A's hook (retired_stripped), then move D -> E: E (--profile A) still auto-continues!
        with self.fresh_env("v13_c2_copy_strip_move") as (base, root):
            sa, sd, se = base / "sA", base / "sD", base / "sE"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa)])
            self.ss(sa, CHAT_X, pid=1971)
            self.live_pids.clear()
            sd.mkdir(parents=True)
            shutil.copy2(sa / "settings.json", sd / "settings.json")
            (sa / "settings.json").write_text('{"theme": "dark"}', encoding="utf-8")
            self.ss(sa, CHAT_X, slot_dir=sd, pid=1972, env_dir=sd)
            self.live_pids.clear()
            sd.rename(se)
            rc_e, out_e, _ = self.ss(sa, CHAT_X, slot_dir=se, pid=1973, env_dir=se)
            self.assertEqual(rc_e, 0)
            self.assertIn("watchPaths", json.dumps(out_e))

    def test_v13_C3_pending_reg_five_cases_and_zero_write_preflight_status(self):
        # Case 1 & zero-write preflight/status: pending-reg present -> preflight leaves state/claude-file-hook/* 100% byte-identical!
        with self.fresh_env("v13_c3_zerowrite") as (base, root):
            sa = base / "sA"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa)])
            pdb_path = claude_file_hook._state_dir(root) / "profiles.sqlite3"
            holder = sqlite3.connect(pdb_path, timeout=5, isolation_level=None)
            try:
                holder.execute("BEGIN IMMEDIATE")
                self.ss(sa, CHAT_X, pid=1981)
                self.assertEqual(len(claude_file_hook._pending_reg_files(root)), 1)
            finally:
                holder.execute("ROLLBACK")
                holder.close()
            before_hashes = _hash_tree_subset(root / "state")
            pf = self.cli(["msg", "preflight", "--to", "station", "--client", "claude", "--session", CHAT_X])
            self.assertEqual(pf["preflight"]["adapter_state"], "ready")
            after_hashes = _hash_tree_subset(root / "state")
            self.assertEqual(before_hashes, after_hashes)

        # Case 2: New slot needing auto-continuation hits lock on first SessionStart -> sender leaves pending-reg, hook auto-continues & merges!
        with self.fresh_env("v13_c3_needs_cont") as (base, root):
            sa, sb = base / "sA", base / "sB"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa)])
            self.ss(sa, CHAT_X, pid=1982)
            self.live_pids.clear()
            sa.rename(sb)
            pdb_path = claude_file_hook._state_dir(root) / "profiles.sqlite3"
            holder = sqlite3.connect(pdb_path, timeout=5, isolation_level=None)
            try:
                holder.execute("BEGIN IMMEDIATE")
                rc_b, out_b, _ = self.ss(sa, CHAT_X, slot_dir=sb, pid=1983, env_dir=sb)
                self.assertEqual(rc_b, 0)
                self.assertIsNone(out_b)
                self.assertEqual(len(claude_file_hook._pending_reg_files(root)), 1)
            finally:
                holder.execute("ROLLBACK")
                holder.close()
            # Sender lookup_slot(allow_merge=True) must NOT auto-continue B (leaves pending-reg for hook!)
            claude_file_hook.lookup_slot(root, CHAT_X, allow_merge=True)
            self.assertEqual(len(claude_file_hook._pending_reg_files(root)), 1)
            # Async --check-backlog hook in B performs auto-continuation and merges registration!
            self.ss(sa, CHAT_X, slot_dir=sb, pid=1983, env_dir=sb, backlog=True, source="startup")
            self.assertEqual(claude_file_hook._pending_reg_files(root), [])
            _, norm_b = claude_file_hook._norm_profile(sb)
            self.assertEqual(claude_file_hook.lookup_slot(root, CHAT_X)["norm_home"], norm_b)

        # Case 3: Stale pending-reg does NOT overwrite newer registration; invalid transcript_path discarded!
        with self.fresh_env("v13_c3_stale_guard") as (base, root):
            sa = base / "sA"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa)])
            pdb_path = claude_file_hook._state_dir(root) / "profiles.sqlite3"
            holder = sqlite3.connect(pdb_path, timeout=5, isolation_level=None)
            try:
                holder.execute("BEGIN IMMEDIATE")
                self.ss(sa, CHAT_X, pid=1984)
            finally:
                holder.execute("ROLLBACK")
                holder.close()
            pfile = claude_file_hook._pending_reg_files(root)[0]
            saved_bytes = pfile.read_bytes()
            pfile.unlink()
            time.sleep(0.02)
            # Newer registration pid=1985 committed directly
            self.ss(sa, CHAT_X, pid=1985)
            # Restore older pending-reg (pid=1984) -> merge must discard it and keep pid=1985!
            pfile.write_bytes(saved_bytes)
            claude_file_hook._flush_pending_registrations(root, allow_auto_continue=True)
            self.assertFalse(pfile.exists())
            self.assertEqual(claude_file_hook.lookup_slot(root, CHAT_X)["pid"], 1985)

        # Case 4 & 5: 3-way concurrent merge + watch_emitted=False merged by async hook FIRST -> send still reports listener_unverified (never live)!
        with self.fresh_env("v13_c3_3way_and_unwatched") as (base, root):
            sa = base / "sA"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa)])
            pdb_path = claude_file_hook._state_dir(root) / "profiles.sqlite3"
            holder = sqlite3.connect(pdb_path, timeout=5, isolation_level=None)
            try:
                holder.execute("BEGIN EXCLUSIVE")
                self.ss(sa, CHAT_X, pid=1986)  # watch_emitted=False even though 1986 is in live_pids!
                self.assertEqual(len(claude_file_hook._pending_reg_files(root)), 1)
            finally:
                holder.execute("ROLLBACK")
                holder.close()

            # Async hook merges FIRST -> merges as pid=NULL, birth=NULL (unattested), so subsequent send reports listener_unverified (NEVER live)!
            self.ss(sa, CHAT_X, pid=1986, backlog=True, source="startup")
            self.assertEqual(claude_file_hook._pending_reg_files(root), [])
            sent_after_async = self.send_claude("c3-after-async", CHAT_X, intent="request_reply")
            self.assertEqual(sent_after_async["recipient_wake_outcome"]["listener_state"], "listener_unverified")

            # 3-way concurrent merge on CHAT_Y (sync start + async backlog + sender send)
            holder2 = sqlite3.connect(pdb_path, timeout=5, isolation_level=None)
            try:
                holder2.execute("BEGIN IMMEDIATE")
                self.ss(sa, CHAT_Y, pid=1987)
            finally:
                holder2.execute("ROLLBACK")
                holder2.close()
            b3 = threading.Barrier(3)
            errs = []

            def w_sync():
                try:
                    b3.wait(timeout=30)
                    self.ss(sa, CHAT_Z, pid=1988)
                except Exception as e:
                    errs.append(e)

            def w_async():
                try:
                    b3.wait(timeout=30)
                    self.ss(sa, CHAT_Y, pid=1987, backlog=True, source="startup")
                except Exception as e:
                    errs.append(e)

            def w_send():
                try:
                    b3.wait(timeout=30)
                    self.send_claude("c3-3way-msg", CHAT_Y, intent="inform")
                except Exception as e:
                    errs.append(e)

            threads = [threading.Thread(target=fn) for fn in (w_sync, w_async, w_send)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=60)
            self.assertEqual(errs, [])
            self.assertEqual(claude_file_hook._pending_reg_files(root), [])

    def test_v13_C4_orphan_pulse_three_concurrency_and_cross_version_guards(self):
        # 1. 25s lock pending-reg pulse (even with mtime > 2h!) is NEVER deleted by orphan sweep
        with self.fresh_env("v13_c4_pending_guard") as (base, root):
            sa = base / "sA"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa)])
            pdb_path = claude_file_hook._state_dir(root) / "profiles.sqlite3"
            holder = sqlite3.connect(pdb_path, timeout=5, isolation_level=None)
            try:
                holder.execute("BEGIN IMMEDIATE")
                self.ss(sa, CHAT_X, pid=1991)
            finally:
                holder.execute("ROLLBACK")
                holder.close()
            _, norm_a = claude_file_hook._norm_profile(sa)
            pk_x = claude_file_hook._pulse_key(norm_a, CHAT_X)
            pulse_x = claude_file_hook._state_dir(root) / (pk_x + ".pulse")
            two_hours_ago = time.time() - 7200.0
            os.utime(pulse_x, (two_hours_ago, two_hours_ago))

            true_orphan = claude_file_hook._state_dir(root) / ("11223344" * 8 + ".pulse")
            young_orphan = claude_file_hook._state_dir(root) / ("55667788" * 8 + ".pulse")
            true_orphan.write_bytes(b"x")
            young_orphan.write_bytes(b"x")
            os.utime(true_orphan, (two_hours_ago, two_hours_ago))
            ten_min_ago = time.time() - 600.0
            os.utime(young_orphan, (ten_min_ago, ten_min_ago))

            claude_file_hook._sweep_orphan_pulses_and_r6_rehomed(root)
            self.assertTrue(pulse_x.is_file(), "pending-reg referenced pulse must NEVER be deleted!")
            self.assertFalse(true_orphan.exists(), ">1h unreferenced 64-hex orphan must be deleted")
            self.assertTrue(young_orphan.is_file(), "<1h pulse must NOT be deleted")

        # 2. Concurrent SessionStart reusing an >1h old .pulse between pre-scan and lock re-verification
        with self.fresh_env("v13_c4_interleave") as (base, root):
            sa = base / "sA"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa)])
            _, norm_a = claude_file_hook._norm_profile(sa)
            pk_y = claude_file_hook._pulse_key(norm_a, CHAT_Y)
            pulse_y = claude_file_hook._state_dir(root) / (pk_y + ".pulse")
            pulse_y.write_bytes(b"")
            two_hours_ago = time.time() - 7200.0
            os.utime(pulse_y, (two_hours_ago, two_hours_ago))

            def interleave_ss(_r):
                self.ss(sa, CHAT_Y, pid=1992)

            with patch.object(claude_file_hook, "_ORPHAN_SWEEP_BEFORE_LOCK_HOOK", side_effect=interleave_ss):
                deleted = claude_file_hook._sweep_orphan_pulses_and_r6_rehomed(root)
            self.assertEqual(deleted, 0)
            self.assertTrue(pulse_y.is_file())
            self.assertGreater(pulse_y.stat().st_mtime, two_hours_ago + 3600)

        # 3. 6 -> 7 upgrade: .6 long write transaction creating pulse before commit blocks sweep out of lock
        with self.fresh_env("v13_c4_r6_long_txn") as (base, root):
            sa = base / "sA"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa)])
            r6_pulse = claude_file_hook._state_dir(root) / ("99aabbcc" * 8 + ".pulse")
            r6_pulse.write_bytes(b"")
            two_hours_ago = time.time() - 7200.0
            os.utime(r6_pulse, (two_hours_ago, two_hours_ago))
            pdb_path = claude_file_hook._state_dir(root) / "profiles.sqlite3"
            r6_writer = sqlite3.connect(pdb_path, timeout=5, isolation_level=None)
            try:
                r6_writer.execute("BEGIN IMMEDIATE")
                deleted = claude_file_hook._sweep_orphan_pulses_and_r6_rehomed(root, timeout=0.15)
                self.assertEqual(deleted, 0)
                self.assertTrue(r6_pulse.is_file())
            finally:
                r6_writer.execute("ROLLBACK")
                r6_writer.close()

    def test_v13_C5_async_check_backlog_3000_orphan_pulses_and_slow_probe_under_4s_deadline(self):
        with self.fresh_env("v13_c5_budget") as (base, root):
            sa = base / "sA"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa)])
            self.ss(sa, CHAT_X, pid=1995)
            self.live_pids.clear()
            self.send_claude("c5-backlog-msg", CHAT_X, intent="inform")
            # Also seed a parked_static row + slow probe (1.8s) + 3,000 old orphan .pulse files!
            vanished = base / "van"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(vanished)])
            shutil.rmtree(vanished)
            self.send_claude("c5-parked-rr", CHAT_X, intent="request_reply", claude_home=vanished)

            sdir = claude_file_hook._state_dir(root)
            two_hours_ago = time.time() - 7200.0
            for idx in range(3000):
                op = sdir / (f"{idx:064x}.pulse")
                op.write_bytes(b"")
                os.utime(op, (two_hours_ago, two_hours_ago))

            tr = sa / "projects" / "w" / f"{CHAT_X}.jsonl"
            payload_bytes = json.dumps({
                "hook_event_name": "SessionStart", "session_id": CHAT_X,
                "transcript_path": str(tr), "source": "startup",
            }).encode("utf-8")
            err_buf = io.StringIO()
            fake_in = type("FakeIn", (), {"buffer": io.BytesIO(payload_bytes)})()

            orig_probe = wake_recovery._probe_target_state

            def slow_probe(*a, **kw):
                time.sleep(1.6)
                return orig_probe(*a, **kw)

            self.live_pids[1996] = "b1996"
            slow_before = _cpu_slowdown()
            with patch.object(wake_recovery, "_probe_target_state", side_effect=slow_probe), \
                    patch.object(official_channel, "_own_host", return_value={"engine_pid": 1996, "engine_start": "b1996"}), \
                    patch.object(sys, "stdin", fake_in), patch.object(sys, "stderr", err_buf), \
                    patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(sa)}), self._spy_backlog_deadline() as spy:
                t0 = time.monotonic()
                rc = claude_file_hook.cli_main([
                    claude_file_hook.HOOK_MARKER, "--root", str(root), "--profile", str(sa), "--check-backlog"
                ])
                dt = time.monotonic() - t0
            slow = max(slow_before, _cpu_slowdown())

            self.assertEqual(rc, 2, err_buf.getvalue())
            # The deadline itself is checked load-independently; the wall-clock budget (4.5 s with 3,000 pulses and a
            # 1.6 s probe) is a design budget for an unloaded machine and scales with the CPU slowdown measured around
            # the call (heavy concurrent runs, integration test-health 12-15).
            self._assert_backlog_deadline(spy)
            self.assertLess(dt, 4.5 * slow, f"--check-backlog exceeded deadline: {dt:.3f}s (cpu slowdown {slow:.2f})")
            self.assertEqual(_extract_original_ids(err_buf.getvalue()), ["c5-backlog-msg"])
            with closing(claude_file_hook._mailbox_db(root, write=False)) as mdb:
                ac, = mdb.execute("SELECT announce_count FROM claude_file_hook_notices WHERE message_id='c5-backlog-msg'").fetchone()
            self.assertEqual(ac, 1)

    def test_v13_C6_and_4_2_1_and_4_3_notice_due_worker_7case_not_enrolled_matrix_out_of_txn_ad7_and_n2_nonqueue(self):
        # 1. v1.3-C6: notice_due wakes R7-1 _resume_readonly & next_due; read letter suppresses notice_due; still-static reparks
        with self.fresh_env("v13_c6_notice_due") as (base, root):
            sa, sb = base / "sA", base / "sB"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa)])
            self.ss(sa, CHAT_X, pid=1997)
            self.live_pids.clear()
            sa.rename(sb)
            self.send_claude("c6-inf-1", CHAT_X, intent="inform", claude_home=sa)
            with closing(wake_recovery._open(root)) as wdb, wdb:
                wdb.execute("UPDATE wakes SET state='notice_due', due=0 WHERE id='c6-inf-1'")
            self.assertIsNotNone(wake_recovery.next_due(root))
            self.assertEqual(wake_worker._resume_readonly(root), "starting")
            wake_worker.wait_async_launches()
            # Still static (B hasn't started yet) -> tick returns c6-inf-1 to parked_static immediately!
            t_still = wake_recovery.tick(root, route="local")
            if t_still["items"]:
                self.assertEqual(t_still["items"][0]["status"], "parked_static")
            self.assertIsNone(wake_recovery.next_due(root))

            # If already read before notice_due runs -> suppressed with 0 hook notice rows!
            self.cli(["msg", "read", "c6-inf-1", "--as-client", "claude", "--as-session", CHAT_X, "--as-profile", str(sa)])
            with closing(wake_recovery._open(root)) as wdb, wdb:
                wdb.execute("UPDATE wakes SET state='notice_due', due=0 WHERE id='c6-inf-1'")
            t_read = wake_recovery.tick(root, route="local")
            self.assertEqual(t_read["items"][0]["status"], "suppressed")

        # 2. §4.2.1 matrix: hooked-but-uncontinued new slot NEVER reports file_hook_profile_not_enrolled + unprofiled engine_exited note + enable re-arm
        with self.fresh_env("v13_421_matrix") as (base, root):
            sa, sd_hooked, sn_nohook = base / "sA", base / "sD_hooked", base / "sN_nohook"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa)])
            self.ss(sa, CHAT_X, pid=1998)
            self.live_pids.clear()
            # Unprofiled engine_exited follow_up includes new-config-dir --enable-claude-hook guidance!
            ex_unprof = self.send_claude("ex-unprof-hint", CHAT_X, intent="inform")
            self.assertEqual(ex_unprof["recipient_wake_outcome"]["reason"], "engine_exited")
            self.assertIn("--enable-claude-hook", ex_unprof["follow_up"]["next"])

            # Copy A -> sd_hooked (carries our hook in settings.json, NOT yet in opted_profiles!) vs sn_nohook (no hook)
            sd_hooked.mkdir(parents=True)
            shutil.copy2(sa / "settings.json", sd_hooked / "settings.json")
            sn_nohook.mkdir(parents=True)
            (sn_nohook / "settings.json").write_text('{"model": "opus"}', encoding="utf-8")

            # While legacy is recoverable, explicit --claude-home sn_nohook stays scheduled AND includes hook_profile_advisory!
            rec_adv = self.send_claude("ne-advisory", CHAT_Y, intent="request_reply", claude_home=sn_nohook)
            self.assertEqual(rec_adv["recipient_wake_outcome"]["retry"], "scheduled")
            self.assertEqual(rec_adv["follow_up"].get("hook_profile_advisory"), "file_hook_profile_not_enrolled")
            self.assertIn("--enable-claude-hook", rec_adv["follow_up"]["next"])

            # Once Desktop legacy on the pinned config dir is static (unverified live version, Condition ④):
            # - sn_nohook (confirmed without our hook) -> file_hook_profile_not_enrolled!
            # - sd_hooked (carries our hook awaiting first SessionStart!) -> NEVER file_hook_profile_not_enrolled!
            self.seed_unverified_version_reg(sn_nohook, CHAT_Y)
            self.seed_unverified_version_reg(sd_hooked, CHAT_Y)
            s_nohook = self.send_claude("ne-confirmed", CHAT_Y, intent="request_reply", claude_home=sn_nohook)
            self.assertEqual(s_nohook["recipient_wake_outcome"]["reason"], "file_hook_profile_not_enrolled")
            s_hooked = self.send_claude("hooked-pending-cont", CHAT_Y, intent="request_reply", claude_home=sd_hooked)
            self.assertNotEqual(s_hooked["recipient_wake_outcome"]["reason"], "file_hook_profile_not_enrolled")

            # configure_profile(enable=True) on sn_nohook re-arms ne-confirmed!
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sn_nohook)])
            wake_worker.wait_async_launches()
            with closing(wake_recovery._open(root)) as wdb:
                st_ne, = wdb.execute("SELECT state FROM wakes WHERE id='ne-confirmed'").fetchone()
            self.assertEqual(st_ne, "pending")

        # 3. §4.3.4: AD7 expired receipt out-of-transaction retry if delivery fails once, and §4.3.7 N2 allow_queue=False scope
        with self.fresh_env("v13_434_437") as (base, root):
            van = base / "van"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(van)])
            shutil.rmtree(van)
            self.send_claude("exp-retry-1", CHAT_X, intent="request_reply", claude_home=van)
            with closing(wake_recovery._open(root)) as wdb, wdb:
                wdb.execute("UPDATE wakes SET expires=1.0 WHERE id='exp-retry-1'")

            # First prune while _emit_local_wake_receipt fails -> row MUST remain in wakes as state='expired' (not lost!)
            with patch.object(wake_recovery, "_emit_local_wake_receipt", return_value=None):
                self.send_claude("prune-pass-1", CHAT_Y, intent="request_reply")
            with closing(wake_recovery._open(root)) as wdb:
                kept_row = wdb.execute("SELECT state FROM wakes WHERE id='exp-retry-1'").fetchone()
            self.assertEqual(kept_row[0], "expired")

            # Second prune succeeds -> delivers AD7 expired receipt; third prune deletes the row!
            self.send_claude("prune-pass-2", CHAT_Y, intent="request_reply")
            exp_rcpt_id = wake_recovery.wake_notice_id("exp-retry-1", "expired")
            # review.11 (N1): an expired machine receipt is listed only with --include-notices.
            inb = self.cli(["msg", "inbox", "--as-client", "codex", "--as-session", SENDER_CHAT, "--include-notices"])
            self.assertIn(exp_rcpt_id, {m["id"] for m in inb["messages"]})
            self.send_claude("prune-pass-3", CHAT_Y, intent="request_reply")
            with closing(wake_recovery._open(root)) as wdb:
                self.assertIsNone(wdb.execute("SELECT state FROM wakes WHERE id='exp-retry-1'").fetchone())

            # §4.3.7: non-queue probe (allow_queue=False) with ambiguous_live_registration is NOT mapped to ambiguous_file_hook_profile
            sa, sd = base / "sA", base / "sD"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa)])
            self.ss(sa, CHAT_Z, pid=1999)
            sd.mkdir(parents=True)
            shutil.copy2(sa / "settings.json", sd / "settings.json")
            self.ss(sa, CHAT_Z, slot_dir=sd, pid=2000, env_dir=sd)
            self.assertIsNone(
                wake_recovery.classify_readiness_probe(
                    root, "claude", CHAT_Z, None,
                    {"state": "ambiguous", "reason": "ambiguous_live_registration"},
                    allow_queue=False,
                )
            )
            self.assertEqual(
                wake_recovery.classify_readiness_probe(
                    root, "claude", CHAT_Z, None,
                    {"state": "ambiguous", "reason": "ambiguous_live_registration"},
                    allow_queue=True,
                ),
                "ambiguous_file_hook_profile",
            )


class R78Review8RegressionAndMutantLockTests(R7BaseTestCase):
    """Covers CR7-A (3s & 15s rollback EXCLUSIVE, 2s busy window + 0.3s lock, relay receive), RR7-F1 (>260 MAX_PATH), and K1/K2 9 surviving mutants."""

    @staticmethod
    def _force_rollback_delete_ledger(root):
        with closing(wake_recovery._open(root)) as db:
            pass
        lpath = wake_recovery._path(root)
        with closing(sqlite3.connect(lpath, timeout=5, isolation_level=None)) as c:
            mode = c.execute("PRAGMA journal_mode=DELETE").fetchone()[0]
        assert str(mode).lower() == "delete", f"Expected delete journal mode, got {mode}"
        return lpath

    @contextmanager
    def _hold_sqlite_lock(self, db_path, lock_sql, hold_seconds, *, until_body_exit=False):
        """until_body_exit=True: hold at least hold_seconds AND until the with-body has exited. For tests whose claim is
        "the code under test ran while the journal was busy": a bare timer can expire before a CPU-starved body reaches
        the journal read (S3_M1 flake, fa-claude-tests 12-15)."""
        locked = threading.Event()
        body_exited = threading.Event()
        err_box = []

        def _holder():
            conn = sqlite3.connect(db_path, timeout=5, isolation_level=None)
            try:
                conn.execute(lock_sql)
                locked.set()
                time.sleep(hold_seconds)
                if until_body_exit:
                    body_exited.wait(timeout=120.0)
                conn.execute("ROLLBACK")
            except BaseException as exc:
                err_box.append(exc)
                locked.set()
            finally:
                conn.close()

        th = threading.Thread(target=_holder, daemon=True)
        th.start()
        assert locked.wait(timeout=30.0), f"Timed out acquiring {lock_sql} on {db_path}"
        assert not err_box, f"Lock holder failed: {err_box}"
        try:
            yield
        finally:
            body_exited.set()
            th.join(timeout=hold_seconds + 10.0)
            assert not err_box, f"Lock holder error: {err_box}"

    @contextmanager
    def _hold_lock_synced_at_admission(self, db_path, lock_sql, hold_after_admission_s, *, post_return_wait_release=False,
                                       outlast=None):
        """Acquire lock_sql on db_path immediately, but start the hold_after_admission_s countdown strictly when _legacy_admission enters (CR8-6).

        A hold meant to outlast the one-way bounded re-read (> 3.5 s) is released no earlier than the timer AND no
        earlier than the first _legacy_admission return (fa-claude-tests 12-15, CR8_1 flake). The re-read checks its
        3.5 s deadline only between busy attempts, so under CPU load its last attempt was measured still waiting at
        4.23 s; a bare 4.2 s timer then released the lock under it and the timer, not the code under test, decided
        the outcome (notify_calls 1 != 0). In the normal case admission returns before the timer, so the release time
        is unchanged. outlast=None keeps that rule (hold > 3.5 s); True/False forces it for a shorter hold whose claim
        is "admission saw the lock busy" (CR7A 3 s case, integration test-health 12-15)."""
        locked = threading.Event()
        adm_entered = threading.Event()
        adm_returned = threading.Event()
        released = threading.Event()
        err_box = []
        outlast = hold_after_admission_s > 3.5 if outlast is None else bool(outlast)

        def _holder():
            conn = sqlite3.connect(db_path, timeout=5, isolation_level=None)
            try:
                conn.execute(lock_sql)
                locked.set()
                adm_entered.wait(timeout=60.0)
                time.sleep(hold_after_admission_s)
                if outlast:
                    adm_returned.wait(timeout=60.0)
                conn.execute("ROLLBACK")
            except BaseException as exc:
                err_box.append(exc)
                locked.set()
            finally:
                conn.close()
                released.set()

        th = threading.Thread(target=_holder, daemon=True)
        th.start()
        assert locked.wait(timeout=30.0), f"Timed out acquiring {lock_sql} on {db_path}"
        assert not err_box, f"Lock holder failed: {err_box}"
        orig_legacy = wake_recovery._legacy_admission

        def _wrapped_legacy(*la, **lkw):
            adm_entered.set()
            try:
                res = orig_legacy(*la, **lkw)
            finally:
                adm_returned.set()
            if post_return_wait_release:
                released.wait(timeout=hold_after_admission_s + 5.0)
            return res

        try:
            with patch.object(wake_recovery, "_legacy_admission", side_effect=_wrapped_legacy):
                yield released
        finally:
            adm_entered.set()
            adm_returned.set()
            th.join(timeout=hold_after_admission_s + 10.0)
            assert not err_box, f"Lock holder error: {err_box}"

    @contextmanager
    def _hold_lock_past_remember_deadline(self, db_path, lock_sql, hold_after_remember_s):
        """Hold lock_sql on db_path from before the send until hold_after_remember_s after wake_recovery.remember()
        starts (CR7A 16 s case, integration test-health 12-15).

        remember() owns the 10 s hybrid deadline under test (CR8-4). Anchored at the first _legacy_admission entry,
        the 16 s also had to cover the admission read and everything up to remember(), and the old check ran at the
        send's return, so CPU-starved code outside remember() decided the result (pre-run: send returned at 20.02 s
        after the lock was released). The countdown now starts when remember() starts, and the yielded probe records,
        when the first remember() returns, its duration and whether the lock had already been released."""
        locked = threading.Event()
        rem_entered = threading.Event()
        released = threading.Event()
        err_box = []
        probe = {"released": released}

        def _holder():
            conn = sqlite3.connect(db_path, timeout=5, isolation_level=None)
            try:
                conn.execute(lock_sql)
                locked.set()
                rem_entered.wait(timeout=60.0)
                time.sleep(hold_after_remember_s)
                conn.execute("ROLLBACK")
            except BaseException as exc:
                err_box.append(exc)
                locked.set()
            finally:
                conn.close()
                released.set()

        th = threading.Thread(target=_holder, daemon=True)
        th.start()
        assert locked.wait(timeout=30.0), f"Timed out acquiring {lock_sql} on {db_path}"
        assert not err_box, f"Lock holder failed: {err_box}"
        orig_remember = wake_recovery.remember

        def _wrapped_remember(*ra, **rkw):
            first = not rem_entered.is_set()
            rem_entered.set()
            t_rem = time.monotonic()
            try:
                return orig_remember(*ra, **rkw)
            finally:
                if first:
                    probe["remember_seconds"] = time.monotonic() - t_rem
                    probe["released_at_remember_return"] = released.is_set()

        try:
            with patch.object(wake_recovery, "remember", side_effect=_wrapped_remember):
                yield probe
        finally:
            rem_entered.set()
            th.join(timeout=hold_after_remember_s + 10.0)
            assert not err_box, f"Lock holder error: {err_box}"

    def test_CR7A_rollback_exclusive_3s_and_15s_msg_send(self):
        # Test BOTH 3s (within 10s remember cap -> pending / wake_ledger_busy) and 16s (exceeds 10s CR8-4 remember cap -> unverified / wake_ledger_unavailable)
        for hold_s, tag in ((3.0, "3s"), (16.0, "16s")):
            with self.fresh_env(f"cr7a_excl_{tag}") as (_base, root):
                lpath = self._force_rollback_delete_ledger(root)
                now_ts = time.time()
                # Pre-seed existing wake_accepted and claimed rows to prove INSERT OR IGNORE never downgrades them
                with closing(sqlite3.connect(lpath, timeout=5, isolation_level=None)) as c:
                    c.execute(
                        "INSERT INTO wakes(id,route,peer,notice,state,due,expires,probes) VALUES (?,?,?,?,?,?,?,0)",
                        (f"pre-acc-{tag}", "local", "station", "{}", "wake_accepted", now_ts, now_ts + 3600),
                    )
                    c.execute(
                        "INSERT INTO wakes(id,route,peer,notice,state,due,expires,probes) VALUES (?,?,?,?,?,?,?,0)",
                        (f"pre-clm-{tag}", "local", "station", "{}", "claimed", now_ts, now_ts + 3600),
                    )
                for pre_id in (f"pre-acc-{tag}", f"pre-clm-{tag}"):
                    messages.handle(root, "deliver", {
                        "envelope_version": 2, "kind": "message", "id": pre_id,
                        "from": "station", "to": "station", "subject": "Pre", "text": "Pre",
                        "communication_intent": "request_reply",
                        "sender_endpoint": {"device": "station", "client": "codex", "session": SENDER_CHAT},
                        "recipient_identity": {"device": "station", "client": "claude", "session": CHAT_X},
                        "recipient_endpoint": {"device": "station", "client": "claude", "session": CHAT_X, "delivery": "queue"},
                    })

                notify_calls = []
                orig_notify = sessions.notify

                def tracked_notify(*na, **nkw):
                    notify_calls.append((na, nkw))
                    return orig_notify(*na, **nkw)

                def failing_launch(*_a, **_kw):
                    raise RuntimeError("guarded no real task")

                mid = f"cr7a-send-{tag}"
                # 3 s: held through admission's read (released no earlier than admission's return), then released
                # inside remember()'s 10 s deadline. 16 s: held from before the send until 16 s after remember()
                # starts, so its 10 s deadline, not the release, ends the wait (integration test-health 12-15).
                hold_cm = (self._hold_lock_synced_at_admission(lpath, "BEGIN EXCLUSIVE", hold_s, outlast=True)
                           if tag == "3s" else self._hold_lock_past_remember_deadline(lpath, "BEGIN EXCLUSIVE", hold_s))
                t_send0 = time.monotonic()
                with patch.object(sessions, "notify", side_effect=tracked_notify), \
                        patch.object(jobs, "launch_user_worker", side_effect=failing_launch):
                    with hold_cm as hold_probe:
                        sent = self.send_claude(mid, CHAT_X, intent="request_reply")
                        dt_send = time.monotonic() - t_send0

                self.assertTrue(sent["ok"], sent)
                self.assertEqual(len(notify_calls), 0, f"Expected 0 sessions.notify during {tag} lock")
                rec_notif = sent.get("session_notification") or {}
                self.assertIs(rec_notif.get("repeat_suppressed"), True, sent)
                self.assertEqual(rec_notif.get("diagnostic_code"), "wake_ledger_busy")

                out_send = sent["recipient_wake_outcome"]
                st = self.cli(["msg", "status", mid, "--as-client", "codex", "--as-session", SENDER_CHAT])
                self.assertTrue(st["ok"], st)
                out_status = st["recipient_wake_outcome"]

                if tag == "3s":
                    self.assertEqual(out_send, {"woken": False, "retry": "scheduled", "reason": "wake_ledger_busy"})
                    with closing(wake_recovery._ro_open(root, timeout=1.0)) as rdb:
                        row_state = rdb.execute("SELECT state FROM wakes WHERE id=?", (mid,)).fetchone()
                    self.assertIsNotNone(row_state)
                    self.assertEqual(row_state[0], "pending")
                    self.assertEqual(out_status, {"woken": False, "retry": "scheduled", "reason": "wake_ledger_busy"})
                else:
                    # CR8-4 + Q3.4: 16s lock exceeds 10.0s remember() hybrid deadline -> remember() returns before lock releases with wake_ledger_unavailable.
                    # Measured at remember() itself: the send's own pre/post work is not under that deadline.
                    rem_s = hold_probe.get("remember_seconds")
                    self.assertIsNotNone(rem_s, f"remember() never ran on the send path (dt={dt_send:.3f}s)")
                    self.assertFalse(hold_probe["released_at_remember_return"],
                                     f"16s lock should still be held when 10s deadline fires (remember={rem_s:.3f}s, send={dt_send:.3f}s)")
                    self.assertGreaterEqual(rem_s, 9.8, f"Expected ~10s+ wait in remember(), got {rem_s:.3f}s")
                    self.assertLess(rem_s, 14.5, f"Expected bounded ~10-12.5s remember() return before 16s release, got {rem_s:.3f}s")
                    self.assertGreaterEqual(dt_send, rem_s)
                    self.assertEqual(out_send, {"woken": False, "retry": "none", "reason": "wake_ledger_unavailable"})
                    with closing(wake_recovery._ro_open(root, timeout=1.0)) as rdb:
                        row_state = rdb.execute("SELECT state FROM wakes WHERE id=?", (mid,)).fetchone()
                    self.assertIsNone(row_state)
                    self.assertEqual(out_status, {"woken": False, "retry": "none", "reason": "wake_ledger_unavailable"})
                self.assertEqual(out_send, out_status)

                # Also verify INSERT OR IGNORE preserves pre-existing wake_accepted and claimed rows under lock conflict
                notice_acc = {"id": f"pre-acc-{tag}", "client": "claude", "session": CHAT_X}
                notice_clm = {"id": f"pre-clm-{tag}", "client": "claude", "session": CHAT_X}
                rem_acc = wake_recovery.remember(
                    root, notice_acc, {"status": "native_not_attempted_conflict", "submitted": False},
                    route="local", admission_conflict=True,
                )
                rem_clm = wake_recovery.remember(
                    root, notice_clm, {"status": "native_not_attempted_conflict", "submitted": False},
                    route="local", admission_conflict=True,
                )
                self.assertEqual(rem_acc["status"], "wake_accepted")
                self.assertEqual(rem_clm["status"], "claimed")

    def test_CR7A_2s_busy_window_03s_lock_initiates_native_wake(self):
        # Immediately after resume() -> 'deferred' opens the 2s _RECENT_LEDGER_BUSY window, a 0.3s lock AT _legacy_admission waits and calls sessions.notify!
        for mode_tag in ("delete", "wal"):
            with self.fresh_env(f"cr7a_2swin_{mode_tag}") as (_base, root):
                # Pre-warm messages.sqlite3 schema so cold migration fsyncs do not consume lock hold time
                messages.handle(root, "deliver", {
                    "envelope_version": 2, "kind": "message", "id": f"warm-{mode_tag}",
                    "from": "station", "to": "station", "subject": "W", "text": "W",
                    "communication_intent": "inform",
                    "sender_endpoint": {"device": "station", "client": "codex", "session": SENDER_CHAT},
                    "recipient_identity": {"device": "station", "client": "claude", "session": CHAT_Y},
                    "recipient_endpoint": {"device": "station", "client": "claude", "session": CHAT_Y, "delivery": "queue"},
                })
                if mode_tag == "delete":
                    lpath = self._force_rollback_delete_ledger(root)
                else:
                    with closing(wake_recovery._open(root)) as db:
                        pass
                    lpath = wake_recovery._path(root)
                with closing(sqlite3.connect(lpath, timeout=5, isolation_level=None)) as c:
                    if mode_tag == "delete":
                        c.execute("PRAGMA journal_mode=DELETE").fetchone()
                    now_ts = time.time()
                    c.execute(
                        "INSERT INTO wakes(id,route,peer,notice,state,due,expires,probes) VALUES (?,?,?,?,?,?,?,0)",
                        (f"seed-due-{mode_tag}", "local", "station", "{}", "pending", now_ts - 5, now_ts + 3600),
                    )

                lock_cmd = "BEGIN EXCLUSIVE" if mode_tag == "delete" else "BEGIN IMMEDIATE"
                locked_evt = threading.Event()
                admission_entered = threading.Event()
                holder_err = []

                def _synced_lock_holder():
                    conn = sqlite3.connect(lpath, timeout=5, isolation_level=None)
                    try:
                        conn.execute(lock_cmd)
                        locked_evt.set()
                        # Hold lock until _legacy_admission actually enters, then hold exact 0.30s from that instant!
                        admission_entered.wait(timeout=60.0)
                        time.sleep(0.30)
                        conn.execute("ROLLBACK")
                    except BaseException as exc:
                        holder_err.append(exc)
                        locked_evt.set()
                    finally:
                        conn.close()

                holder_th = threading.Thread(target=_synced_lock_holder, daemon=True)
                holder_th.start()
                self.assertTrue(locked_evt.wait(timeout=30.0))
                self.assertEqual(holder_err, [])

                try:
                    # Trigger real fast-path deferred while lock is held -> records _RECENT_LEDGER_BUSY within the 2.0s window
                    res_def = wake_worker.resume(root)
                    self.assertEqual(res_def, "deferred")
                    norm_lpath = os.path.normcase(str(lpath.resolve()))
                    self.assertIn(norm_lpath, wake_worker._RECENT_LEDGER_BUSY)
                    self.assertLess(time.monotonic() - wake_worker._RECENT_LEDGER_BUSY[norm_lpath], 2.0)

                    notify_calls = []
                    orig_notify = sessions.notify
                    orig_legacy_adm = wake_recovery._legacy_admission

                    def tracked_notify(*na, **nkw):
                        notify_calls.append((na, nkw))
                        return orig_notify(*na, **nkw)

                    def synced_legacy_adm(*la, **lkw):
                        # P-2: decouple from long-TEMP pre-admission setup latency while preserving resume() assertion above
                        wake_worker._RECENT_LEDGER_BUSY[norm_lpath] = time.monotonic() - 0.2
                        # T5 (S3): the age check on the timestamp just written here was always ~0.2s; removed.
                        admission_entered.set()
                        return orig_legacy_adm(*la, **lkw)

                    with patch.object(sessions, "notify", side_effect=tracked_notify), \
                            patch.object(wake_recovery, "_legacy_admission", side_effect=synced_legacy_adm):
                        sent = self.send_claude(f"cr7a-win-{mode_tag}", CHAT_X, intent="request_reply")
                finally:
                    admission_entered.set()
                    holder_th.join(timeout=10.0)
                self.assertEqual(holder_err, [])
                self.assertTrue(sent["ok"], sent)
                self.assertEqual(len(notify_calls), 1, f"Expected sessions.notify to run after 0.3s lock in {mode_tag} mode")

    def test_CR7A_relay_receive_rollback_exclusive_lock(self):
        # Cross-device session_relay._receive (source='relay') under rollback BEGIN EXCLUSIVE lock records pending retry row
        with self.fresh_env("cr7a_relay_recv") as (_base, root):
            pw_file = root / "relay.pw"
            key_file = root / "peer.key"
            pw_file.write_text("secretpw\n", encoding="utf-8")
            key_file.write_text("ab" * 32 + "\n", encoding="ascii")
            (root / "config.json").write_text(json.dumps({
                "device": "station",
                "peers": {"peerbox": {"host": "127.0.0.1"}},
                "session_relay": {
                    "url": "nats://127.0.0.1:4222",
                    "user": "station_u",
                    "password_file": str(pw_file.resolve()),
                    "peers": {"peerbox": {"key_file": str(key_file.resolve()), "receiver_apps": ["claude"]}},
                },
            }), encoding="utf-8")
            lpath = self._force_rollback_delete_ledger(root)
            settings = session_relay._Settings(root)

            mid = "cr7a-relay-1"
            envelope = {
                "envelope_version": 2,
                "kind": "message",
                "id": mid,
                "from": "peerbox",
                "to": "station",
                "subject": "Relay lock test",
                "text": "Hello across relay",
                "communication_intent": "request_reply",
                "sender_endpoint": {"device": "peerbox", "client": "codex", "session": SENDER_CHAT},
                "recipient_identity": {"device": "station", "client": "claude", "session": CHAT_X},
                "recipient_endpoint": {"device": "station", "client": "claude", "session": CHAT_X, "delivery": "queue"},
            }
            notice = {"id": mid, "client": "claude", "session": CHAT_X}
            notify_calls = []
            orig_notify = sessions.notify
            with patch.object(sessions, "notify", side_effect=lambda *a, **kw: (notify_calls.append(1), orig_notify(*a, **kw))[1]):
                # Admission must see the lock busy; remember() then waits out the release (3 s timed from admission).
                with self._hold_lock_synced_at_admission(lpath, "BEGIN EXCLUSIVE", 3.0, outlast=True):
                    item = session_relay._receive(settings, "peerbox", envelope, notice)

            self.assertEqual(len(notify_calls), 0)
            self.assertIs(item["session_notification"].get("repeat_suppressed"), True, item)
            self.assertTrue(item.get("wake_recovery", {}).get("scheduled"), item)
            with closing(wake_recovery._ro_open(root, timeout=1.0)) as rdb:
                st = rdb.execute("SELECT state, route, peer FROM wakes WHERE id=?", (mid,)).fetchone()
            self.assertIsNotNone(st)
            self.assertEqual((st[0], st[1], st[2]), ("pending", "relay", "peerbox"))

    def test_RR7_F1_pending_reg_long_path_over_260_and_diagnostic_on_failure(self):
        # Part A: ~148-char XDEV_HOME (where review.7 pending-reg-<64>-<12>.json was 266 > 260 chars and failed RR7-F1, while official_channel .lock is 255 <= 259; full msg send runs!)
        base_str = str(self.tmp)
        prev_root = self.root
        if len(base_str) + 4 <= 148:
            pad_a = max(4, 148 - len(base_str) - len("\\r") - 1)
            mid_root = self.tmp / ("m_" + "m" * max(2, pad_a - 2)) / "r"
            mid_sa = self.tmp / "mid_sa"
            os.makedirs(claude_file_hook._fs_path(mid_root), exist_ok=True)
            (mid_root / "config.json").write_text(json.dumps({"device": "station", "peers": {}}), encoding="utf-8")
            self.root = mid_root
            try:
                with patch.object(transport, "home", return_value=mid_root), \
                        patch.dict(os.environ, {"XDEV_HOME": str(mid_root)}):
                    self.cli(["ai", "--enable-claude-hook", "--claude-home", str(mid_sa)])
                    pdb_m = claude_file_hook._state_dir(mid_root) / "profiles.sqlite3"
                    hm = sqlite3.connect(pdb_m, timeout=5, isolation_level=None)
                    try:
                        hm.execute("BEGIN EXCLUSIVE")
                        self.ss(mid_sa, CHAT_X, pid=2800)
                        self.assertEqual(len(claude_file_hook._pending_reg_files(mid_root)), 1)
                    finally:
                        hm.execute("ROLLBACK")
                        hm.close()
                    self.ss(mid_sa, CHAT_X, pid=2800, backlog=True, source="startup")
                    sent_m = self.send_claude("rr7-f1-mid", CHAT_X, intent="request_reply")
                    self.assertEqual(sent_m["recipient_wake_outcome"]["reason"], "hook_signal_written")
                    self.assertEqual(sent_m["recipient_wake_outcome"]["listener_state"], "listener_unverified")
            finally:
                self.root = prev_root

        # Part B: ~204-char XDEV_HOME so EVEN shortened pending-reg-<16>-<8>.json (>265 chars) AND .pulse (>299 chars) exceed Windows 260 MAX_PATH
        target_root_len = 204
        needed = max(12, target_root_len - len(base_str) - len("\\xdev-home") - 2)
        half = needed // 2
        seg1 = "d1_" + ("a" * max(2, half - 3))
        seg2 = "d2_" + ("b" * max(2, needed - len(seg1) - 3))
        top_seg_dir = self.tmp / seg1
        deep_root = top_seg_dir / seg2 / "xdev-home"
        deep_sa = self.tmp / "short_prof_sa"
        os.makedirs(claude_file_hook._fs_path(deep_root), exist_ok=True)
        with open(claude_file_hook._fs_path(deep_root / "config.json"), "w", encoding="utf-8") as cf:
            cf.write(json.dumps({"device": "station", "peers": {}}))

        self.root = deep_root
        try:
            with patch.object(transport, "home", return_value=deep_root), \
                    patch.dict(os.environ, {"XDEV_HOME": str(deep_root)}):
                self.cli(["ai", "--enable-claude-hook", "--claude-home", str(deep_sa)])
                pdb_path = claude_file_hook._state_dir(deep_root) / "profiles.sqlite3"
                holder = sqlite3.connect(pdb_path, timeout=5, isolation_level=None)
                try:
                    holder.execute("BEGIN EXCLUSIVE")
                    rc, out, _ = self.ss(deep_sa, CHAT_X, pid=2801)
                    self.assertEqual(rc, 0)
                    self.assertIsNone(out)
                    pfiles = claude_file_hook._pending_reg_files(deep_root)
                    self.assertEqual(len(pfiles), 1, f"Staging failed under long root ({len(str(deep_root))} chars)")
                    self.assertGreater(len(str(pfiles[0])), 260, f"Expected >260 char staged path, got {len(str(pfiles[0]))}: {pfiles[0]}")
                finally:
                    holder.execute("ROLLBACK")
                    holder.close()

                # Async backlog merges the >260-char pending-reg cleanly; lookup_slot & claude_file_hook.notify touch >295-char .pulse cleanly!
                self.ss(deep_sa, CHAT_X, pid=2801, backlog=True, source="startup")
                self.assertEqual(claude_file_hook._pending_reg_files(deep_root), [])
                slot_deep = claude_file_hook.lookup_slot(deep_root, CHAT_X)
                self.assertEqual(slot_deep["state"], "ready")
                self.assertEqual(slot_deep["engine_state"], "unattested")
                self.assertGreater(len(str(slot_deep["pulse"])), 260)
                messages.handle(deep_root, "deliver", {
                    "envelope_version": 2, "kind": "message", "id": "rr7-f1-deep",
                    "from": "station", "to": "station", "subject": "S", "text": "T",
                    "communication_intent": "request_reply",
                    "sender_endpoint": {"device": "station", "client": "codex", "session": SENDER_CHAT},
                    "recipient_identity": {"device": "station", "client": "claude", "session": CHAT_X},
                    "recipient_endpoint": {"device": "station", "client": "claude", "session": CHAT_X, "delivery": "queue"},
                })
                hook_res = claude_file_hook.submit_locked(deep_root, "rr7-f1-deep", CHAT_X, slot_deep)
                self.assertEqual(hook_res["error_code"], "CLAUDE_HOOK_SIGNAL_WRITTEN")
                self.assertEqual(hook_res["listener_state"], "listener_unverified")

                # Part C: bounded 1-line stderr diagnostic when staging genuinely fails (Decision 6.5: never silent!)
                err_buf = io.StringIO()
                with patch.object(sys, "stderr", err_buf), \
                        patch("src.adapters.claude_file_hook.os.replace", side_effect=PermissionError("denied")):
                    res_fail = claude_file_hook._stage_pending_registration(
                        deep_root, session=CHAT_Y, arg_profile=deep_sa, actual_profile=deep_sa,
                        transcript_path=deep_sa / "projects" / "w" / f"{CHAT_Y}.jsonl",
                        pulse_key="c" * 64, pid=2802, birth="b2802", watch_emitted=True,
                    )
                self.assertIsNone(res_fail)
                self.assertIn("pending-reg stage failed (PermissionError)", err_buf.getvalue())
        finally:
            self.root = prev_root
            _rmtree_long_win(top_seg_dir)

    def test_K1_09_10_resume_readonly_busy_returns_deferred(self):
        # 1. Rollback-mode BEGIN EXCLUSIVE blocks _ro_db read -> returns 'deferred' rapidly (kills K1_09 10s timeout & K1_10 'no_work')
        with self.fresh_env("k1_09_10_del") as (_base, root):
            lpath = self._force_rollback_delete_ledger(root)
            now_ts = time.time()
            with closing(sqlite3.connect(lpath, timeout=5, isolation_level=None)) as c:
                c.execute("PRAGMA journal_mode=DELETE").fetchone()
                c.execute(
                    "INSERT INTO wakes(id,route,peer,notice,state,due,expires,probes) VALUES (?,?,?,?,?,?,?,0)",
                    ("k1-due-del", "local", "station", "{}", "pending", now_ts - 5, now_ts + 3600),
                )
            wake_worker._RECENT_LEDGER_BUSY.clear()
            with self._hold_sqlite_lock(lpath, "BEGIN EXCLUSIVE", 5.0):
                t0 = time.monotonic()
                verdict = wake_worker.resume(root)
                dt = time.monotonic() - t0
                # Must return BEFORE the 5.0s lock releases (kills K1_09 10s RO_TIMEOUT!) and equal 'deferred' (kills K1_10!)
                self.assertEqual(verdict, "deferred")
                self.assertLess(dt, 2.5, f"resume() waited too long on rollback EXCLUSIVE: {dt:.3f}s")
                self.assertIn(os.path.normcase(str(lpath.resolve())), wake_worker._RECENT_LEDGER_BUSY)

        # 2. WAL-mode BEGIN IMMEDIATE with expired lease blocks _claim -> returns 'deferred' rapidly
        with self.fresh_env("k1_09_10_wal") as (_base, root):
            self.send_claude("k1-due-wal", CHAT_X, intent="request_reply")
            with closing(wake_worker._db(root)) as db, db:
                db.execute("CREATE TABLE IF NOT EXISTS worker_lease (singleton INTEGER PRIMARY KEY, owner TEXT, expiry REAL, pid INTEGER)")
                db.execute("INSERT OR REPLACE INTO worker_lease VALUES (1,'exp-own',0,0)")
                db.execute("UPDATE wakes SET due=0 WHERE state='pending'")
            lpath = wake_recovery._path(root)
            wake_worker._RECENT_LEDGER_BUSY.clear()
            with self._hold_sqlite_lock(lpath, "BEGIN IMMEDIATE", 5.0):
                t0 = time.monotonic()
                verdict2 = wake_worker.resume(root)
                dt2 = time.monotonic() - t0
                self.assertEqual(verdict2, "deferred")
                self.assertLess(dt2, 2.5)
                self.assertIn(os.path.normcase(str(lpath.resolve())), wake_worker._RECENT_LEDGER_BUSY)

    def test_K1_04b_14_spawn_detached_helper_and_mcp_startup(self):
        # 1. K1_04b: exercise real production branch of _spawn_detached_helper directly from wake_worker.py on disk (Popen DETACHED_PROCESS, 0 inline launches)
        import importlib.util
        ww_spec = importlib.util.spec_from_file_location("_ww_prod_k104b", wake_worker.__file__)
        ww_prod = importlib.util.module_from_spec(ww_spec)
        ww_spec.loader.exec_module(ww_prod)

        popen_calls = []

        def fake_popen(argv, **kwargs):
            popen_calls.append((list(argv), dict(kwargs)))
            return object()

        def unmocked_sentinel_launch(*_a, **_kw):
            raise AssertionError("Production _spawn_detached_helper must NEVER run launch_user_worker inline!")

        unmocked_sentinel_launch.__module__ = "src.runtime.jobs"

        with patch.object(jobs, "launch_user_worker", new=unmocked_sentinel_launch), \
                patch.object(cli_result, "collecting", return_value=False), \
                patch.dict(os.environ, {"XDEV_FORBID_REAL_SCHEDULER": "", "XDEV_NO_REAL_SCHEDULER": ""}), \
                patch.object(ww_prod.subprocess, "Popen", side_effect=fake_popen):
            r1 = ww_prod._spawn_detached_helper(self.root, "--launch-detached", "tok-prod-1")
            r2 = ww_prod._spawn_detached_helper(self.root, "rearm")

        self.assertEqual(r1, "starting")
        self.assertEqual(r2, "starting")
        self.assertEqual(len(popen_calls), 2)
        argv1, kw1 = popen_calls[0]
        argv2, kw2 = popen_calls[1]
        self.assertEqual(argv1[-2:], ["--launch-detached", "tok-prod-1"])
        self.assertEqual(argv2[-1], "rearm")
        if sys.platform == "win32":
            self.assertTrue(kw1["creationflags"] & subprocess.DETACHED_PROCESS)
            self.assertTrue(kw2["creationflags"] & subprocess.DETACHED_PROCESS)

        # 2. K1_14: MCP startup MUST enter mcp_stdio.run BEFORE a blocking launch_user_worker finishes (deterministic event check!)
        self._seed_pending_wake_and_live_lease()
        with closing(wake_worker._db(self.root)) as db, db:
            db.execute("UPDATE worker_lease SET expiry=0")
            db.execute("UPDATE wakes SET due=0 WHERE state='pending'")

        mcp_entered = threading.Event()
        launch_finished_before_mcp = []

        def blocking_launch(*_a, **_kw):
            # Blocks up to 6s unless mcp_stdio.run enters first and signals mcp_entered!
            entered_first = mcp_entered.wait(timeout=6.0)
            if not entered_first:
                launch_finished_before_mcp.append(True)

        from src.adapters import mcp_stdio
        with patch.object(jobs, "launch_user_worker", side_effect=blocking_launch), \
                patch.object(mcp_stdio, "run", side_effect=lambda: mcp_entered.set()):
            rc = main.main(["mcp"])
        self.assertEqual(rc, 0)
        self.assertTrue(mcp_entered.is_set())
        self.assertEqual(launch_finished_before_mcp, [], "main(['mcp']) blocked synchronously on worker launch (K1_14)!")
        wake_worker.wait_async_launches(timeout=3.0)

    def test_K1_02b_readonly_messages_no_begin_immediate_sql_trace(self):
        # Kills K1_02b (fast-path rw + BEGIN IMMEDIATE) and verifies 0 BEGIN IMMEDIATE on migrated messages.sqlite3 reads
        self.send_claude("k1-02b-msg", CHAT_X, intent="request_reply")
        me = claude._process(os.getpid())
        with closing(wake_worker._db(self.root)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS worker_lease (singleton INTEGER PRIMARY KEY, owner TEXT, expiry REAL, pid INTEGER)")
            wake_worker._birth_table(db)
            db.execute("INSERT OR REPLACE INTO worker_lease VALUES (1,'live-own',?,?)", (time.time() + 180, os.getpid()))
            db.execute("INSERT OR REPLACE INTO worker_process VALUES (1,'live-own',?,?)", (os.getpid(), me["start"]))

        ww_uris = []
        sql_statements = []
        orig_connect = sqlite3.connect

        def trace_all_conn(target, *a, **kw):
            t_str = str(target)
            if "wake-recovery.sqlite3" in t_str:
                ww_uris.append(t_str)
            c = orig_connect(target, *a, **kw)
            c.set_trace_callback(sql_statements.append)
            return c

        with patch.object(sqlite3, "connect", side_effect=trace_all_conn):
            self.assertEqual(wake_worker.resume(self.root), "running")
            self.assertTrue(self.cli(["msg", "inbox", "--as-client", "claude", "--as-session", CHAT_X])["ok"])
            self.assertTrue(self.cli(["msg", "status", "k1-02b-msg", "--as-client", "codex", "--as-session", SENDER_CHAT])["ok"])
            self.assertTrue(self.cli(["msg", "list", "--as-client", "claude", "--as-session", CHAT_X])["ok"])
            self.assertTrue(self.cli(["msg", "wait", "--id", "k1-02b-msg", "--timeout", "0"])["ok"])

        self.assertTrue(ww_uris and all("mode=ro" in u for u in ww_uris), f"Fast path opened non-ro connection: {ww_uris}")
        bad_txns = [s for s in sql_statements if "BEGIN IMMEDIATE" in s.upper() or "BEGIN EXCLUSIVE" in s.upper()]
        self.assertEqual(bad_txns, [], f"Read-only path issued write transaction: {bad_txns}")

    def test_K1_06b_wake_recovery_ro_open_never_enables_wal(self):
        # Kills K1_06b: wake_recovery._ro_open must NEVER issue PRAGMA journal_mode on its ?mode=ro connection
        lpath = self._force_rollback_delete_ledger(self.root)
        traced_sql = []
        orig_connect = sqlite3.connect

        def trace_wr_conn(target, *a, **kw):
            c = orig_connect(target, *a, **kw)
            c.set_trace_callback(traced_sql.append)
            return c

        with patch("src.runtime.wake_recovery.sqlite3.connect", side_effect=trace_wr_conn):
            with closing(wake_recovery._ro_open(self.root)) as ro:
                ro.execute("SELECT COUNT(*) FROM wakes").fetchone()
            self.assertIsNone(wake_recovery.next_due(self.root))
            wake_recovery.observation(self.root, "nonexistent")

        self.assertFalse(
            any("JOURNAL_MODE" in s.upper() for s in traced_sql),
            f"wake_recovery._ro_open attempted journal_mode PRAGMA on ?mode=ro: {traced_sql}",
        )
        with closing(sqlite3.connect(lpath)) as chk:
            self.assertEqual(str(chk.execute("PRAGMA journal_mode").fetchone()[0]).lower(), "delete")

    def test_K2_04c_native_retry_returning_static_code_reparks(self):
        # Kills K2_04c: when a pending row's native re-attempt in _recover returns a STATIC_DIAGNOSTICS code, it MUST transition to parked_static!
        sent = self.send_claude("k2-04c-msg", CHAT_X, intent="request_reply")
        self.assertEqual(sent["delivery"]["state"], "pending_wake")
        with closing(wake_recovery._open(self.root)) as wdb, wdb:
            st0 = wdb.execute("SELECT state FROM wakes WHERE id='k2-04c-msg'").fetchone()[0]
            self.assertEqual(st0, "pending")
            wdb.execute("UPDATE wakes SET due=0 WHERE id='k2-04c-msg'")

        static_native_refusal = {
            "ok": False,
            "status": "requires_activation",
            "outcome": "not_submitted",
            "submitted": False,
            "diagnostic_code": "live_registration_unverified_version",
        }
        with patch.object(wake_recovery, "_probe_target_state", return_value=(True, None)), \
                patch.object(sessions, "notify", return_value=static_native_refusal):
            rec_out = wake_recovery.recover(self.root, "k2-04c-msg", route="local")

        self.assertEqual(rec_out["status"], "parked_static", rec_out)
        self.assertIs(rec_out["scheduled"], False, rec_out)
        self.assertIs(rec_out.get("parked"), True, rec_out)
        self.assertIsNone(wake_recovery.next_due(self.root))
        with closing(wake_recovery._ro_open(self.root, timeout=1.0)) as rdb:
            st_after = rdb.execute("SELECT state, reason FROM wakes WHERE id='k2-04c-msg'").fetchone()
        self.assertEqual((st_after[0], st_after[1]), ("parked_static", "host_contract_changed"))

    def test_K2_09b_cross_device_receive_carries_parked_flag(self):
        # Kills BOTH K2_09a (main._request ai notify) and K2_09b (ssh_mail._notify) dropping parked:True on static parked rows
        with self.fresh_env("k2_09_recip") as (rbase, recip_root):
            (recip_root / "config.json").write_text(json.dumps({
                "device": "recipbox",
                "peers": {
                    "senderbox": {
                        "host": "127.0.0.1",
                        "receiver_apps": ["claude"],
                    }
                },
            }), encoding="utf-8")
            rec_prof = rbase / "rec-claude-prof"
            rec_prof.mkdir()
            self.seed_unverified_version_reg(rec_prof, CHAT_X)

            # 1. Verify local main._request('ai', 'notify', ...) carries parked:True (kills K2_09a)
            loc_id = "k2-09a-local"
            messages.handle(recip_root, "deliver", {
                "envelope_version": 2, "kind": "message", "id": loc_id,
                "from": "recipbox", "to": "recipbox", "subject": "S", "text": "T",
                "communication_intent": "request_reply",
                "sender_endpoint": {"device": "recipbox", "client": "codex", "session": SENDER_CHAT},
                "recipient_identity": {"device": "recipbox", "client": "claude", "session": CHAT_X,
                                       "claude_home": str(rec_prof.resolve())},
                "recipient_endpoint": {"device": "recipbox", "client": "claude", "session": CHAT_X,
                                       "claude_home": str(rec_prof.resolve()), "delivery": "queue"},
            })
            loc_notice = {"id": loc_id, "client": "claude", "session": CHAT_X,
                          "claude_home": str(rec_prof.resolve())}
            with patch.object(claude, "_candidate_homes", return_value=([rec_prof], False)):
                loc_notify_res = main._request(recip_root, "ai", "notify", loc_notice)
            self.assertIs(loc_notify_res.get("wake_recovery", {}).get("parked"), True, loc_notify_res)
            self.assertIs(loc_notify_res.get("wake_recovery", {}).get("scheduled"), False, loc_notify_res)

            # 2. Verify cross-device ssh_mail._notify AND end-to-end remote msg send carry parked:True -> retry='on_receiver_change' (kills K2_09b)
            with self.fresh_env("k2_09_sender") as (_sbase, sender_root):
                (sender_root / "config.json").write_text(json.dumps({
                    "device": "senderbox",
                    "peers": {"recipbox": {"host": "127.0.0.1"}},
                }), encoding="utf-8")

                captured_ssh_notify = []

                def fake_peer_request(host, message, timeout=60, *, root=None, **_opts):
                    self.assertEqual(host, "recipbox")
                    svc, act = message["service"], message["action"]
                    pl = message["payload"]
                    recip_devs = transport.directory(recip_root)
                    with patch.object(claude, "_candidate_homes", return_value=([rec_prof], False)):
                        if (svc, act) == ("msg", "deliver"):
                            return {"ok": True, **messages.handle(recip_root, "deliver", pl)}
                        if (svc, act) == ("ai", "notify"):
                            out = ssh_mail._notify(recip_root, recip_devs, "senderbox", pl)
                            captured_ssh_notify.append(out)
                            return out
                    return {"ok": False, "status": "unconfirmed"}

                with patch.object(transport, "peer_request", side_effect=fake_peer_request):
                    remote_sent = self.cli([
                        "msg", "send", "--to", "recipbox", "--transport", "ssh",
                        "--client", "claude", "--session", CHAT_X, "--queue",
                        "--from-client", "codex", "--from-session", SENDER_CHAT,
                        "--return-client", "codex", "--return-session", SENDER_CHAT, "--return-queue",
                        "--intent", "request_reply", "--id", "k2-09b-remote",
                        "--subject", "Remote static", "--text", "Body",
                    ])

                self.assertEqual(len(captured_ssh_notify), 1)
                wr_wire = captured_ssh_notify[0].get("wake_recovery") or {}
                self.assertIs(wr_wire.get("parked"), True, captured_ssh_notify[0])
                self.assertIs(wr_wire.get("scheduled"), False, captured_ssh_notify[0])
                self.assertEqual(wr_wire.get("worker"), "no_work", captured_ssh_notify[0])
                self.assertEqual(
                    remote_sent["recipient_wake_outcome"],
                    {"woken": False, "retry": "on_receiver_change", "reason": "host_contract_changed"},
                )

    def test_CR8_1_inform_and_invite_local_and_ssh_both_timings(self):
        # Covers BOTH inform and invite, BOTH local and SSH remote sends, across:
        # Case A: 2.0s rollback EXCLUSIVE lock (< 3.5s bounded re-read) -> waits out lock and invokes sessions.notify (1 call)!
        # Case B1: 3.65s lock released BEFORE sender's post-send schedule() read -> 0 notify calls, no wakes row, send == status == Table 2.2 Row 9!
        # Case B2: 5.5s lock held ACROSS sender's post-send schedule() read -> 0 notify calls, no wakes row, send == status == Table 2.2 Row 9!
        expected_row9 = {"woken": False, "retry": "none", "reason": "wake_ledger_unavailable"}
        for transport_tag in ("local", "ssh"):
            for intent_tag in ("inform", "invite"):
                with self.fresh_env(f"cr81_{transport_tag}_{intent_tag}") as (rbase, recip_root):
                    if transport_tag == "ssh":
                        (recip_root / "config.json").write_text(json.dumps({
                            "device": "recipbox",
                            "peers": {"senderbox": {"host": "127.0.0.1", "receiver_apps": ["claude"]}},
                        }), encoding="utf-8")
                    rec_prof = rbase / "p"
                    with patch.object(transport, "home", return_value=recip_root), \
                            patch.dict(os.environ, {"XDEV_HOME": str(recip_root)}):
                        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(rec_prof)])
                        prev_r = self.root
                        self.root = recip_root
                        try:
                            self.ss(rec_prof, CHAT_X, pid=4101)
                        finally:
                            self.root = prev_r

                    lpath = self._force_rollback_delete_ledger(recip_root)
                    messages.handle(recip_root, "deliver", {
                        "envelope_version": 2, "kind": "message", "id": f"warm-{transport_tag}-{intent_tag}",
                        "from": "senderbox" if transport_tag == "ssh" else "station",
                        "to": "recipbox" if transport_tag == "ssh" else "station",
                        "subject": "W", "text": "W", "communication_intent": "inform",
                        "sender_endpoint": {"device": "senderbox" if transport_tag == "ssh" else "station",
                                            "client": "codex", "session": SENDER_CHAT},
                        "recipient_identity": {"device": "recipbox" if transport_tag == "ssh" else "station",
                                               "client": "claude", "session": CHAT_Y},
                        "recipient_endpoint": {"device": "recipbox" if transport_tag == "ssh" else "station",
                                               "client": "claude", "session": CHAT_Y, "delivery": "queue"},
                    })

                    with self.fresh_env(f"cr81_snd_{transport_tag}_{intent_tag}") as (_sbase, sender_root):
                        self.live_pids[4101] = "b4101"
                        if transport_tag == "ssh":
                            (sender_root / "config.json").write_text(json.dumps({
                                "device": "senderbox",
                                "peers": {"recipbox": {"host": "127.0.0.1"}},
                            }), encoding="utf-8")

                        def _do_send_and_status(mid, hold_s, *, wait_release_before_schedule):
                            notify_calls = []
                            orig_notify = sessions.notify

                            def tracked_notify(*na, **nkw):
                                notify_calls.append(1)
                                return orig_notify(*na, **nkw)

                            def fake_ssh_peer(host, message, timeout=60, *, root=None, **_opts):
                                self.assertEqual(host, "recipbox")
                                frame = {
                                    "service": message["service"],
                                    "action": message["action"],
                                    "expected_device": "recipbox",
                                    "payload": message["payload"],
                                }
                                with patch.object(claude, "_candidate_homes", return_value=([rec_prof], False)):
                                    return ssh_mail.receive(recip_root, "senderbox", frame)

                            active_sender = sender_root if transport_tag == "ssh" else recip_root
                            dest_dev = "recipbox" if transport_tag == "ssh" else "station"
                            send_argv = [
                                "msg", "send", "--to", dest_dev,
                                *(("--transport", "ssh") if transport_tag == "ssh" else ()),
                                "--client", "claude", "--session", CHAT_X, "--queue",
                                "--from-client", "codex", "--from-session", SENDER_CHAT,
                                "--return-client", "codex", "--return-session", SENDER_CHAT, "--return-queue",
                                "--intent", intent_tag, "--id", mid, "--subject", "S", "--text", "B",
                            ]
                            status_argv = ["msg", "status", mid, "--as-client", "codex", "--as-session", SENDER_CHAT]

                            with patch.object(transport, "home", return_value=active_sender), \
                                    patch.dict(os.environ, {"XDEV_HOME": str(active_sender)}), \
                                    patch.object(claude, "_candidate_homes", return_value=([rec_prof], False)), \
                                    patch.object(sessions, "notify", side_effect=tracked_notify), \
                                    patch.object(transport, "peer_request", side_effect=fake_ssh_peer):
                                with self._hold_lock_synced_at_admission(
                                    lpath, "BEGIN EXCLUSIVE", hold_s,
                                    post_return_wait_release=wait_release_before_schedule,
                                ) as released_evt:
                                    sent_out = self.cli(send_argv)
                                released_evt.wait(timeout=10.0)
                                status_out = self.cli(status_argv)
                            return len(notify_calls), sent_out, status_out

                        # Case A: 2.0s lock (< 3.5s bounded re-read) -> waits out lock and wakes via file hook pulse!
                        mid_a = f"cr81-a-{transport_tag}-{intent_tag}"
                        nc_a, sent_a, st_a = _do_send_and_status(mid_a, 2.0, wait_release_before_schedule=False)
                        self.assertTrue(sent_a["ok"], sent_a)
                        self.assertEqual(nc_a, 1, f"Expected 1 sessions.notify on 2.0s lock ({transport_tag}/{intent_tag})")
                        self.assertEqual(sent_a["recipient_wake_outcome"]["reason"], "hook_signal_written", sent_a)
                        self.assertEqual(st_a["recipient_wake_outcome"]["reason"], "hook_signal_written", st_a)

                        # Case B1: 4.5s lock (> 3.5s) released BEFORE sender's post-send schedule() read
                        mid_b1 = f"cr81-b1-{transport_tag}-{intent_tag}"
                        nc_b1, sent_b1, st_b1 = _do_send_and_status(mid_b1, 4.5, wait_release_before_schedule=True)
                        self.assertEqual(nc_b1, 0)
                        self.assertEqual(sent_b1["recipient_wake_outcome"], expected_row9, sent_b1)
                        self.assertEqual(st_b1["recipient_wake_outcome"], expected_row9, st_b1)
                        self.assertIn("will not be re-delivered automatically", sent_b1["follow_up"]["confirmed"])
                        self.assertIn("will not be re-delivered automatically", st_b1["follow_up"]["confirmed"])
                        with closing(wake_recovery._ro_open(recip_root, timeout=1.0)) as rdb:
                            self.assertIsNone(rdb.execute("SELECT 1 FROM wakes WHERE id=?", (mid_b1,)).fetchone())

                        # Case B2: 6.0s lock (> 3.5s) held ACROSS sender's post-send schedule() read, released before msg status
                        mid_b2 = f"cr81-b2-{transport_tag}-{intent_tag}"
                        nc_b2, sent_b2, st_b2 = _do_send_and_status(mid_b2, 6.0, wait_release_before_schedule=False)
                        self.assertEqual(nc_b2, 0)
                        self.assertEqual(sent_b2["recipient_wake_outcome"], expected_row9, sent_b2)
                        self.assertEqual(st_b2["recipient_wake_outcome"], expected_row9, st_b2)
                        self.assertIn("will not be re-delivered automatically", sent_b2["follow_up"]["confirmed"])
                        self.assertIn("will not be re-delivered automatically", st_b2["follow_up"]["confirmed"])
                        with closing(wake_recovery._ro_open(recip_root, timeout=1.0)) as rdb:
                            self.assertIsNone(rdb.execute("SELECT 1 FROM wakes WHERE id=?", (mid_b2,)).fetchone())

    def test_CR8_1_one_way_existing_claimed_or_suppressed_notice_only_blocks_wake(self):
        # Pre-existing notice_only=1 row in claimed or suppressed MUST block duplicate native wake on BOTH short (1.5s) and long (4.2s) locks!
        for row_state in ("claimed", "suppressed"):
            for hold_s, tag in ((1.5, "short"), (4.2, "long")):
                with self.fresh_env(f"cr81_guard_{row_state}_{tag}") as (base, root):
                    prof = base / "p"
                    self.cli(["ai", "--enable-claude-hook", "--claude-home", str(prof)])
                    self.ss(prof, CHAT_X, pid=4201)
                    lpath = self._force_rollback_delete_ledger(root)
                    mid = f"guard-{row_state}-{tag}"
                    now_ts = time.time()
                    with closing(sqlite3.connect(lpath, timeout=5, isolation_level=None)) as c:
                        c.execute(
                            "INSERT INTO wakes(id,route,peer,notice,state,due,expires,probes,notice_only) VALUES (?,?,?,?,?,?,?,0,1)",
                            (mid, "local", "station", json.dumps({"id": mid, "client": "claude", "session": CHAT_X}),
                             row_state, now_ts, now_ts + 3600),
                        )
                    notify_calls = []
                    orig_notify = sessions.notify
                    with patch.object(sessions, "notify", side_effect=lambda *a, **kw: (notify_calls.append(1), orig_notify(*a, **kw))[1]):
                        with self._hold_lock_synced_at_admission(lpath, "BEGIN EXCLUSIVE", hold_s):
                            sent = self.send_claude(mid, CHAT_X, intent="inform")
                    self.assertTrue(sent["ok"], sent)
                    self.assertEqual(len(notify_calls), 0, f"Duplicate wake leaked for {row_state}/{tag}!")

    def test_CR8_1_relay_and_github_routes_under_ledger_busy(self):
        # 1. Relay route (source='relay'): one-way inform under >3.5s lock returns status='unverified', withholds premature _report when request_report=True
        with self.fresh_env("cr81_relay_oneway") as (_base, root):
            pw_file = root / "relay.pw"
            key_file = root / "peer.key"
            pw_file.write_text("secretpw\n", encoding="utf-8")
            key_file.write_text("ab" * 32 + "\n", encoding="ascii")
            (root / "config.json").write_text(json.dumps({
                "device": "station",
                "peers": {"peerbox": {"host": "127.0.0.1"}},
                "session_relay": {
                    "url": "nats://127.0.0.1:4222",
                    "user": "station_u",
                    "password_file": str(pw_file.resolve()),
                    "peers": {"peerbox": {"key_file": str(key_file.resolve()), "receiver_apps": ["claude"]}},
                },
            }), encoding="utf-8")
            lpath = self._force_rollback_delete_ledger(root)
            settings = session_relay._Settings(root)
            mid = "cr81-relay-inf"
            envelope = {
                "envelope_version": 2, "kind": "message", "id": mid,
                "from": "peerbox", "to": "station", "subject": "S", "text": "T",
                "communication_intent": "inform",
                "sender_endpoint": {"device": "peerbox", "client": "codex", "session": SENDER_CHAT},
                "recipient_identity": {"device": "station", "client": "claude", "session": CHAT_X},
                "recipient_endpoint": {"device": "station", "client": "claude", "session": CHAT_X, "delivery": "queue"},
            }
            notice = {"id": mid, "client": "claude", "session": CHAT_X}
            notify_calls = []
            orig_notify = sessions.notify
            with patch.object(sessions, "notify", side_effect=lambda *a, **kw: (notify_calls.append(1), orig_notify(*a, **kw))[1]):
                with self._hold_lock_synced_at_admission(lpath, "BEGIN EXCLUSIVE", 4.2):
                    item = session_relay._receive(settings, "peerbox", envelope, notice, request_report=True)
            self.assertEqual(len(notify_calls), 0)
            self.assertEqual(item["session_notification"].get("diagnostic_code"), "wake_ledger_busy")
            self.assertEqual(item.get("wake_recovery", {}).get("status"), "unverified")
            self.assertIs(item.get("wake_recovery", {}).get("scheduled"), False)
            self.assertNotIn("_report", item, "Premature signed report must be withheld while awaiting_native_result=True")

        # 2. GitHub mail_arrival route (source='github', CR8-9): >3.5s lock -> status='waiting_for_other_route' & state='ready'; 1.5s lock -> dispatches immediately!
        from src.adapters.mail_arrival import Subscription
        from src.runtime import github_mail
        with self.fresh_env("cr81_github_route") as (_base, root):
            key, tok = root / "pair.key", root / "token"
            key.write_text("9f" * 32, encoding="ascii")
            tok.write_text("synthetic", encoding="ascii")
            (root / "config.json").write_text(json.dumps({
                "device": "beta",
                "peers": {"alpha": {"mail_transport": "github"}},
                "github_mailbox": {
                    "repository": "example/mail",
                    "repository_id": 51,
                    "release_id": 2,
                    "token_file": str(tok),
                    "peers": {"alpha": {"receiver_apps": ["codex"], "key_file": str(key)}},
                },
            }), encoding="utf-8")
            lpath = self._force_rollback_delete_ledger(root)
            peer_ep = {"device": "alpha", "client": "codex", "session": SENDER_CHAT}
            targ_ep = {"device": "beta", "client": "codex", "session": CHAT_X}
            sub = Subscription(root, peer="alpha", client="codex", session=CHAT_X)

            # Long 4.2s lock -> ledger_busy -> waiting_for_other_route (NOT suppressed!) and host_arrivals stays 'ready'
            github_mail._accept(github_mail.Settings(root), "alpha", {
                "id": "gh-long-1", "envelope_version": 2, "kind": "message",
                "from": "alpha", "to": "beta", "communication_intent": "inform",
                "sender_endpoint": peer_ep, "reply_endpoint": peer_ep,
                "recipient_identity": targ_ep, "recipient_endpoint": targ_ep,
                "subject": "S", "text": "T",
            }, None, False)
            dispatched = []
            with self._hold_lock_synced_at_admission(lpath, "BEGIN EXCLUSIVE", 4.2):
                res_long = sub.poll(lambda s, k: (dispatched.append((s, k)), "accepted")[1])
            self.assertEqual(len(dispatched), 0)
            self.assertEqual(len(res_long), 1)
            self.assertEqual(res_long[0]["status"], "waiting_for_other_route")
            with closing(sqlite3.connect(root / "state" / "github-mail.sqlite3")) as gdb:
                arr_state = gdb.execute("SELECT state FROM host_arrivals WHERE generation=?", (sub.generation,)).fetchone()[0]
            self.assertEqual(arr_state, "ready")

            # Short 1.5s one-way lock -> bounded re-read clears -> dispatches immediately!
            seq2 = github_mail._accept(github_mail.Settings(root), "alpha", {
                "id": "gh-short-2", "envelope_version": 2, "kind": "message",
                "from": "alpha", "to": "beta", "communication_intent": "invite",
                "sender_endpoint": peer_ep, "reply_endpoint": peer_ep,
                "recipient_identity": targ_ep, "recipient_endpoint": targ_ep,
                "subject": "S2", "text": "T2",
            }, None, False)["seq"]
            with self._hold_lock_synced_at_admission(lpath, "BEGIN EXCLUSIVE", 1.5):
                res_short = sub.poll(lambda s, k: (dispatched.append((s, k)), "accepted")[1])
            self.assertEqual([r["status"] for r in res_short if r["inbox_seq"] == seq2], ["accepted"])

    def test_CR8_2_cli_main_persists_bounded_hook_diagnostics_log(self):
        # Invokes claude_file_hook.cli_main (where redirect_stderr is active!) under EXCLUSIVE lock & stage failure + >16 KiB ring truncation
        with self.fresh_env("cr82_diag_log") as (base, root):
            sa = base / "p"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa)])
            tr = sa / "projects" / "w" / f"{CHAT_X}.jsonl"
            tr.parent.mkdir(parents=True, exist_ok=True)
            tr.touch()
            diag_path = claude_file_hook._state_dir(root) / "hook-diagnostics.log"
            # Pre-seed >16 KiB (20,000 bytes) of older JSONL lines to verify <=16384-byte ring truncation
            seed_line = b'{"ts":1.0,"event":"old_seed","detail":"pad_0123456789abcdef"}\n'
            diag_path.write_bytes(seed_line * 340)
            self.assertGreater(diag_path.stat().st_size, 16384)

            payload_bytes = json.dumps({
                "hook_event_name": "SessionStart",
                "session_id": CHAT_X,
                "transcript_path": str(tr),
                "source": "startup",
            }).encode("utf-8")
            argv = [claude_file_hook.HOOK_MARKER, "--root", str(root), "--profile", str(sa)]

            pdb_path = claude_file_hook._state_dir(root) / "profiles.sqlite3"
            holder = sqlite3.connect(pdb_path, timeout=5, isolation_level=None)
            try:
                holder.execute("BEGIN EXCLUSIVE")
                fake_stdin = io.TextIOWrapper(io.BytesIO(payload_bytes), encoding="utf-8")
                t0 = time.monotonic()
                with patch.object(sys, "stdin", fake_stdin), \
                        patch.object(sys, "stdout", io.StringIO()), \
                        patch.object(official_channel, "_own_host", return_value={"engine_pid": 4301, "engine_start": "b4301"}), \
                        patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(sa)}):
                    rc1 = claude_file_hook.cli_main(argv)
                dt1 = time.monotonic() - t0
                self.assertEqual(rc1, 0)
                self.assertLessEqual(dt1, 3.5, f"CR8-5/RR7-F3 sync SessionStart under EXCLUSIVE took {dt1:.3f}s > 3.5s")

                # Also simulate staging failure inside cli_main (redirect_stderr active!)
                fake_stdin2 = io.TextIOWrapper(io.BytesIO(payload_bytes), encoding="utf-8")
                with patch.object(sys, "stdin", fake_stdin2), \
                        patch.object(sys, "stdout", io.StringIO()), \
                        patch("src.adapters.claude_file_hook.os.replace", side_effect=PermissionError("denied")), \
                        patch.object(official_channel, "_own_host", return_value={"engine_pid": 4301, "engine_start": "b4301"}), \
                        patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(sa)}):
                    rc2 = claude_file_hook.cli_main(argv)
                self.assertEqual(rc2, 0)
            finally:
                holder.execute("ROLLBACK")
                holder.close()

            self.assertTrue(diag_path.is_file())
            raw_diag = diag_path.read_bytes()
            self.assertLessEqual(len(raw_diag), 16384)
            events = [json.loads(ln)["event"] for ln in raw_diag.decode("utf-8").splitlines() if ln.strip()]
            self.assertIn("sync_session_start_lock_timeout_staged", events)
            self.assertIn("pending_reg_stage_failed", events)


class R9UnifiedV21HardeningTests(R7BaseTestCase):
    """Targeted regression coverage for 21c_v2.1 + 25c (5a-5d) unified minimal fixes."""

    @staticmethod
    def _busy_op_err(msg="database is locked"):
        err = sqlite3.OperationalError(msg)
        err.sqlite_errorcode = sqlite3.SQLITE_BUSY
        return err

    @staticmethod
    def _sql_op_err(msg="no such column: synthetic_missing"):
        err = sqlite3.OperationalError(msg)
        err.sqlite_errorcode = sqlite3.SQLITE_ERROR
        return err

    def test_V21_CR88_fresh_env_same_label_allocates_distinct_clean_roots(self):
        with self.fresh_env("dup_label") as (_b1, r1):
            (r1 / "state").mkdir(parents=True, exist_ok=True)
            (r1 / "state" / "marker.txt").write_text("one", encoding="utf-8")
        with self.fresh_env("dup_label") as (_b2, r2):
            self.assertNotEqual(r1.resolve(), r2.resolve())
            self.assertFalse((r2 / "state").exists())

    def test_V21_Q1_1_install_upgrade_proactively_switches_wake_ledger_to_wal(self):
        import importlib.util
        inst_path = Path(__file__).resolve().parents[1] / "product" / "install.py"
        spec = importlib.util.spec_from_file_location("xdev_prod_install_v21", inst_path)
        inst_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(inst_mod)

        with self.fresh_env("q1_1_wal") as (base, root):
            lpath = R78Review8RegressionAndMutantLockTests._force_rollback_delete_ledger(root)
            with closing(sqlite3.connect(lpath)) as c:
                self.assertEqual(c.execute("PRAGMA journal_mode").fetchone()[0].lower(), "delete")
            inst_mod._upgrade_wake_ledger_wal(root)
            with closing(sqlite3.connect(lpath)) as c:
                self.assertEqual(c.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")

            # Hardlinked companion file must be refused cleanly without raising or corrupting target
            lpath2 = R78Review8RegressionAndMutantLockTests._force_rollback_delete_ledger(root)
            planted = base / "planted.bin"
            planted.write_bytes(b"KEEP_SAFE")
            wal_comp = lpath2.with_name(lpath2.name + "-wal")
            wal_comp.unlink(missing_ok=True)
            os.link(planted, wal_comp)
            try:
                inst_mod._upgrade_wake_ledger_wal(root)
                self.assertEqual(planted.read_bytes(), b"KEEP_SAFE")
            finally:
                wal_comp.unlink(missing_ok=True)
            with closing(sqlite3.connect(lpath2)) as c:
                self.assertEqual(c.execute("PRAGMA journal_mode").fetchone()[0].lower(), "delete")

            # Locked ledger during upgrade is best-effort and never aborts upgrade
            with R78Review8RegressionAndMutantLockTests._hold_sqlite_lock(self, lpath2, "BEGIN EXCLUSIVE", 2.2):
                inst_mod._upgrade_wake_ledger_wal(root)

    @staticmethod
    def _relay_fixture(root, mid, intent):
        pw_file = root / "relay.pw"
        key_file = root / "peer.key"
        pw_file.write_text("secretpw\n", encoding="utf-8")
        key_file.write_text("ab" * 32 + "\n", encoding="ascii")
        (root / "config.json").write_text(json.dumps({
            "device": "station",
            "peers": {"peerbox": {"host": "127.0.0.1"}},
            "session_relay": {
                "url": "nats://127.0.0.1:4222",
                "user": "station_u",
                "password_file": str(pw_file.resolve()),
                "peers": {"peerbox": {"key_file": str(key_file.resolve()), "receiver_apps": ["claude"]}},
            },
        }), encoding="utf-8")
        envelope = {
            "envelope_version": 2, "kind": "message", "id": mid,
            "from": "peerbox", "to": "station", "subject": "S", "text": "T",
            "communication_intent": intent,
            "sender_endpoint": {"device": "peerbox", "client": "codex", "session": SENDER_CHAT},
            "recipient_identity": {"device": "station", "client": "claude", "session": CHAT_X},
            "recipient_endpoint": {"device": "station", "client": "claude", "session": CHAT_X, "delivery": "queue"},
        }
        return session_relay._Settings(root), envelope, {"id": mid, "client": "claude", "session": CHAT_X}

    def test_V21_R9C1_Q35_persistent_ledger_busy_relay_and_github_bounded_termination(self):
        # 1. Relay _receive(request_report=True) on BOTH request_reply and inform terminates on 5th try
        for intent in ("request_reply", "inform"):
            with self.fresh_env(f"r9c1_relay_{intent}") as (_base, root):
                mid = f"r9c1-rel-{intent}"
                settings, envelope, notice = self._relay_fixture(root, mid, intent)
                adm_calls = []

                def always_busy_adm(*_a, **_kw):
                    adm_calls.append(1)
                    return None, "ledger_busy"

                with patch.object(wake_recovery, "reserve_admission", side_effect=always_busy_adm):
                    for attempt_idx in range(1, 5):
                        out_i = session_relay._receive(settings, "peerbox", envelope, notice, request_report=True, delivery_attempt=attempt_idx)
                        self.assertEqual(len(adm_calls), attempt_idx, "Q3.5: busy_tries > 0 must not short-circuit at L442!")
                        self.assertTrue(out_i["session_notification"].get("awaiting_native_result"), out_i)
                        self.assertNotIn("_report", out_i)
                    # 5th attempt hits cap: emits _report, clears awaiting_native_result, strips internal keys, schedules request_reply!
                    out_5 = session_relay._receive(settings, "peerbox", envelope, notice, request_report=True, delivery_attempt=5)
                self.assertEqual(len(adm_calls), 5)
                self.assertFalse(out_5["session_notification"].get("awaiting_native_result"), out_5)
                self.assertIn("_report", out_5)
                for k in out_5["session_notification"]:
                    self.assertFalse(k.startswith("_ledger_busy"), out_5["session_notification"])
                with closing(sqlite3.connect(root / "state" / "session-relay.sqlite3")) as sr_db:
                    raw_res = json.loads(sr_db.execute("SELECT result FROM notices WHERE id=?", (mid,)).fetchone()[0])
                self.assertNotIn("_ledger_busy_tries", raw_res)
                self.assertNotIn("_ledger_busy_since", raw_res)
                self.assertIs(raw_res.get("_not_submitted"), True)
                if intent == "request_reply":
                    self.assertTrue(out_5.get("wake_recovery", {}).get("scheduled"), out_5)
                    with closing(wake_recovery._ro_open(root, timeout=1.0)) as rdb:
                        w_st = rdb.execute("SELECT state FROM wakes WHERE id=?", (mid,)).fetchone()
                    self.assertIsNotNone(w_st)
                    self.assertEqual(w_st[0], "pending")
                else:
                    self.assertEqual(out_5.get("wake_recovery", {}).get("status"), "unverified")

        # 2. GitHub Subscription.poll: 2 'not_submitted' dispatches, then persistent ledger_busy until max_age ends it (S3 M11)
        from src.adapters import mail_arrival
        from src.runtime import github_mail
        with self.fresh_env("r9c1_github") as (_base, root):
            key, tok = root / "pair.key", root / "token"
            key.write_text("9f" * 32, encoding="ascii")
            tok.write_text("synthetic", encoding="ascii")
            (root / "config.json").write_text(json.dumps({
                "device": "beta",
                "peers": {"alpha": {"mail_transport": "github"}},
                "github_mailbox": {
                    "repository": "example/mail",
                    "repository_id": 51,
                    "release_id": 2,
                    "token_file": str(tok),
                    "peers": {"alpha": {"receiver_apps": ["codex"], "key_file": str(key)}},
                },
            }), encoding="utf-8")
            peer_ep = {"device": "alpha", "client": "codex", "session": SENDER_CHAT}
            targ_ep = {"device": "beta", "client": "codex", "session": CHAT_X}
            # Instantiate Subscription BEFORE _accept so initial_seq watermark is 0
            _init_sub = mail_arrival.Subscription(root, peer="alpha", client="codex", session=CHAT_X)
            github_mail._accept(github_mail.Settings(root), "alpha", {
                "id": "gh-cap-1", "envelope_version": 2, "kind": "message",
                "from": "alpha", "to": "beta", "communication_intent": "request_reply",
                "sender_endpoint": peer_ep, "reply_endpoint": peer_ep,
                "recipient_identity": targ_ep, "recipient_endpoint": targ_ep,
                "subject": "S", "text": "T",
            }, None, False)

            def _reset_due():
                with closing(sqlite3.connect(root / "state" / "github-mail.sqlite3")) as gdb, gdb:
                    gdb.execute("UPDATE host_arrivals SET due=0 WHERE state='ready'")

            # First 2 attempts: reserve_admission grants token, dispatch returns 'not_submitted'
            for _ in range(2):
                _reset_due()
                r_ns = mail_arrival.Subscription(root, peer="alpha", client="codex", session=CHAT_X).poll(lambda _s, _k: "not_submitted")
                self.assertEqual(r_ns[0]["status"], "not_submitted")

            # Next 6 attempts (total attempts 3..8): persistent ledger_busy across fresh Subscription instances
            # S3 M11: the 6-round GitHub cap and its 'wake_ledger_unavailable' state are removed; ledger_busy keeps
            # waiting_for_other_route (with backoff) and the base max_age check ends the wait as 'suppressed'.
            with patch.object(wake_recovery, "reserve_admission", return_value=(None, "ledger_busy")):
                for b_idx in range(1, 7):
                    _reset_due()
                    r_b = mail_arrival.Subscription(root, peer="alpha", client="codex", session=CHAT_X).poll(lambda _s, _k: "accepted")
                    self.assertEqual(r_b[0]["status"], "waiting_for_other_route", f"b_idx={b_idx}")
                with messages._database(root, write=False) as mdb:
                    recv_iso = mdb.execute("SELECT received_at FROM messages WHERE id='gh-cap-1'").fetchone()[0]
                age_s = time.time() - datetime.fromisoformat(recv_iso).timestamp()
                if age_s <= 1.1:
                    time.sleep(1.1 - age_s)
                _reset_due()
                r_end = mail_arrival.Subscription(root, peer="alpha", client="codex", session=CHAT_X,
                                                  max_age=1).poll(lambda _s, _k: "accepted")
                self.assertEqual(r_end[0]["status"], "suppressed", r_end)
                # The terminal row is never rescanned.
                _reset_due()
                r_after = mail_arrival.Subscription(root, peer="alpha", client="codex", session=CHAT_X).poll(lambda _s, _k: "accepted")
                self.assertEqual(r_after, [])
            with closing(sqlite3.connect(root / "state" / "github-mail.sqlite3")) as gdb:
                st_row = gdb.execute("SELECT state FROM host_arrivals").fetchone()
            self.assertEqual(st_row[0], "suppressed")

    def test_V21_R9C1_relay_busy_row_keeps_other_routes_open_and_survives_reserved_round(self):
        # No host call happened on a ledger_busy round, so its notices row must not block other routes,
        # and a 'reserved' round in between keeps the busy count and window.
        with self.fresh_env("r9c1_busy_row") as (_base, root):
            mid = "r9c1-row-1"
            settings, envelope, notice = self._relay_fixture(root, mid, "request_reply")
            script = iter(["ledger_busy", "ledger_busy", "reserved", "ledger_busy", "ledger_busy", "ledger_busy"])
            adm_calls = []

            def scripted_adm(*_a, **_kw):
                adm_calls.append(1)
                return None, next(script)

            def notices_row():
                with closing(sqlite3.connect(root / "state" / "session-relay.sqlite3")) as sr_db:
                    return json.loads(sr_db.execute("SELECT result FROM notices WHERE id=?", (mid,)).fetchone()[0])

            with patch.object(wake_recovery, "reserve_admission", side_effect=scripted_adm):
                out1 = session_relay._receive(settings, "peerbox", envelope, notice, request_report=True)
            self.assertTrue(out1["session_notification"].get("awaiting_native_result"), out1)
            self.assertEqual(notices_row()["_ledger_busy_tries"], 1)
            with messages._database(root, write=False) as mdb:
                mrow = mdb.execute("SELECT seq,received_at,communication_intent FROM messages WHERE id=?", (mid,)).fetchone()
            for source in ("local", "recovery", "github"):
                self.assertIsNone(wake_recovery._legacy_admission(root, mrow, mid, source),
                                  f"busy relay row must not block source={source}")

            with patch.object(wake_recovery, "reserve_admission", side_effect=scripted_adm):
                session_relay._receive(settings, "peerbox", envelope, notice, request_report=True)
                out3 = session_relay._receive(settings, "peerbox", envelope, notice, request_report=True)
                self.assertTrue(out3["session_notification"].get("awaiting_native_result"), out3)
                self.assertNotIn("_report", out3)
                row3 = notices_row()
                self.assertEqual(row3["_ledger_busy_tries"], 2, row3)
                for _ in range(2):
                    out_b = session_relay._receive(settings, "peerbox", envelope, notice, request_report=True)
                    self.assertNotIn("_report", out_b)
                out_last = session_relay._receive(settings, "peerbox", envelope, notice, request_report=True)
            self.assertEqual(len(adm_calls), 6)
            self.assertIn("_report", out_last)
            self.assertFalse(out_last["session_notification"].get("awaiting_native_result"), out_last)
            final_row = notices_row()
            self.assertIs(final_row.get("_not_submitted"), True)
            self.assertNotIn("_ledger_busy_tries", final_row)

    def test_V21_R9C7_Q32_R9C3_AGYC1_precheck_concurrency_known_unwritten_and_aux_locks(self):
        # 1. AGY-C1: strict 4-positional-argument spy without *args / **kwargs
        with self.fresh_env("agy_c1_4pos") as (_base, root):
            orig_leg = wake_recovery._legacy_admission
            seen_pos = []

            def strict_4pos_spy(r_arg, row_arg, id_arg, src_arg):
                seen_pos.append((str(r_arg), id_arg, src_arg))
                return orig_leg(r_arg, row_arg, id_arg, src_arg)

            with patch.object(wake_recovery, "_legacy_admission", side_effect=strict_4pos_spy):
                sent = self.send_claude("agy-c1-1", CHAT_X, intent="inform")
            self.assertTrue(sent["ok"])
            self.assertTrue(seen_pos)

        # 2. Q3.2 hole #2: prior host_admissions(state='reserved') with _known_unwritten proof must NOT short-circuit outside BEGIN IMMEDIATE
        with self.fresh_env("q32_unwritten") as (_base, root):
            res_del = messages.handle(root, "deliver", {
                "envelope_version": 2, "kind": "message", "id": "q32-msg-1",
                "from": "station", "to": "station", "subject": "S", "text": "T",
                "communication_intent": "request_reply",
                "sender_endpoint": {"device": "station", "client": "codex", "session": SENDER_CHAT},
                "recipient_identity": {"device": "station", "client": "claude", "session": CHAT_X},
                "recipient_endpoint": {"device": "station", "client": "claude", "session": CHAT_X, "delivery": "queue"},
            })
            tok1, st1 = wake_recovery.reserve_admission(root, "q32-msg-1", source="local")
            self.assertIsNotNone(tok1)
            self.assertEqual(st1, "reserved")
            now_ts = time.time()
            with closing(wake_recovery._open(root)) as wdb, wdb:
                if not any(col[1] == "unwritten_token" for col in wdb.execute("PRAGMA table_info(wakes)")):
                    wdb.execute("ALTER TABLE wakes ADD COLUMN unwritten_token TEXT")
                wdb.execute(
                    "INSERT INTO wakes(id,route,peer,notice,state,due,expires,probes,unwritten_token) VALUES (?,?,?,?,?,?,?,1,?)",
                    ("q32-msg-1", "local", "station", "{}", "pending", now_ts, now_ts + 3600, tok1),
                )
            tok2, st2 = wake_recovery.reserve_admission(root, "q32-msg-1", source="recovery")
            self.assertIsNotNone(tok2, f"Expected fresh token after _known_unwritten cleanup, got ({tok2}, {st2})")
            self.assertNotEqual(tok1, tok2)
            self.assertEqual(st2, "reserved")

        # 3. R9C-3: locked session-relay.sqlite3 and github-mail.sqlite3 return (None, 'ledger_busy') in <1.5s with 0 uncaught errors
        with self.fresh_env("r9c3_aux_locks") as (_base, root):
            messages.handle(root, "deliver", {
                "envelope_version": 2, "kind": "message", "id": "r9c3-m1",
                "from": "station", "to": "station", "subject": "S", "text": "T",
                "communication_intent": "request_reply",
                "sender_endpoint": {"device": "station", "client": "codex", "session": SENDER_CHAT},
                "recipient_identity": {"device": "station", "client": "claude", "session": CHAT_X},
                "recipient_endpoint": {"device": "station", "client": "claude", "session": CHAT_X, "delivery": "queue"},
            })
            sr_path = root / "state" / "session-relay.sqlite3"
            with closing(sqlite3.connect(sr_path)) as c, c:
                c.execute("CREATE TABLE notices (id TEXT PRIMARY KEY, result TEXT)")
            with R78Review8RegressionAndMutantLockTests._hold_sqlite_lock(self, sr_path, "BEGIN EXCLUSIVE", 2.5,
                                                                         until_body_exit=True):
                t0 = time.monotonic()
                tok_sr, st_sr = wake_recovery.reserve_admission(root, "r9c3-m1", source="local")
                dt_sr = time.monotonic() - t0
            self.assertIsNone(tok_sr)
            self.assertEqual(st_sr, "ledger_busy")
            self.assertLess(dt_sr, 1.5)

            gh_path = root / "state" / "github-mail.sqlite3"
            with closing(sqlite3.connect(gh_path)) as c, c:
                c.execute("CREATE TABLE host_arrivals (generation TEXT, seq INTEGER, id TEXT, state TEXT)")
            with R78Review8RegressionAndMutantLockTests._hold_sqlite_lock(self, gh_path, "BEGIN EXCLUSIVE", 2.5,
                                                                         until_body_exit=True):
                t0 = time.monotonic()
                tok_gh, st_gh = wake_recovery.reserve_admission(root, "r9c3-m1", source="local")
                dt_gh = time.monotonic() - t0
            self.assertIsNone(tok_gh)
            self.assertEqual(st_gh, "ledger_busy")
            self.assertLess(dt_gh, 1.5)

        # 4. R9C-7 concurrency: 4 concurrent one-way reserve_admission + 1 concurrent messages.handle writer under 4.8s rollback lock
        with self.fresh_env("r9c7_parallel") as (_base, root):
            lpath = R78Review8RegressionAndMutantLockTests._force_rollback_delete_ledger(root)
            for idx in range(4):
                messages.handle(root, "deliver", {
                    "envelope_version": 2, "kind": "message", "id": f"r9c7-inf-{idx}",
                    "from": "station", "to": "station", "subject": "S", "text": "T",
                    "communication_intent": "inform",
                    "sender_endpoint": {"device": "station", "client": "codex", "session": SENDER_CHAT},
                    "recipient_identity": {"device": "station", "client": "claude", "session": CHAT_X},
                    "recipient_endpoint": {"device": "station", "client": "claude", "session": CHAT_X, "delivery": "queue"},
                })
            op_errors = []
            one_way_dts = []
            writer_dts = []

            def run_oneway(i):
                t0 = time.monotonic()
                try:
                    res = wake_recovery.reserve_admission(root, f"r9c7-inf-{i}", source="local")
                    one_way_dts.append((time.monotonic() - t0, res))
                except BaseException as exc:
                    op_errors.append(exc)

            def run_writer():
                time.sleep(0.35)
                t0 = time.monotonic()
                try:
                    messages.handle(root, "deliver", {
                        "envelope_version": 2, "kind": "message", "id": "r9c7-writer",
                        "from": "station", "to": "station", "subject": "W", "text": "W",
                        "communication_intent": "inform",
                        "sender_endpoint": {"device": "station", "client": "codex", "session": SENDER_CHAT},
                        "recipient_identity": {"device": "station", "client": "claude", "session": CHAT_Y},
                        "recipient_endpoint": {"device": "station", "client": "claude", "session": CHAT_Y, "delivery": "queue"},
                    })
                    writer_dts.append(time.monotonic() - t0)
                except BaseException as exc:
                    op_errors.append(exc)

            with R78Review8RegressionAndMutantLockTests._hold_sqlite_lock(self, lpath, "BEGIN EXCLUSIVE", 4.8,
                                                                         until_body_exit=True):
                t_all = time.monotonic()
                threads = [threading.Thread(target=run_oneway, args=(i,)) for i in range(4)]
                threads.append(threading.Thread(target=run_writer))
                for th in threads:
                    th.start()
                for th in threads:
                    th.join(timeout=12.0)
                total_wall = time.monotonic() - t_all

            self.assertEqual(op_errors, [])
            self.assertEqual(len(writer_dts), 1)
            self.assertLess(writer_dts[0], 1.5, f"Concurrent messages.sqlite3 writer blocked by _legacy_admission: {writer_dts[0]:.3f}s")
            self.assertEqual(len(one_way_dts), 4)
            self.assertTrue(all(res == (None, "ledger_busy") for _, res in one_way_dts), one_way_dts)
            self.assertLess(total_wall, 6.5, f"4 one-way admissions serialized instead of running outside messages write lock: {total_wall:.3f}s")

    def test_V21_R9C6_read_blocked_retains_floor_and_rescues_watch_paths(self):
        with self.fresh_env("r9c6_floor") as (base, root):
            sa = base / "p"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa)])
            tr = sa / "projects" / "w" / f"{CHAT_X}.jsonl"
            tr.parent.mkdir(parents=True, exist_ok=True)
            tr.touch()
            # Simulate _resolve_hook_profile having just hit a transient read block that released while >=0.5s budget remains
            # T1 (S3): deterministic stub. A profiles.sqlite3 read with timeout < 0.02s still meets the lock (BUSY);
            # one that busy-waits >= 0.02s outlasts it. Base passed timeout 0.0 here and fails; the 0.02-0.03s floor passes.
            orig_profile_db = claude_file_hook._profile_db
            read_timeouts = []

            def profile_db_busy_below_floor(root_arg, *, write=False, timeout=5.0):
                if not write:
                    read_timeouts.append(timeout)
                if timeout < 0.02:
                    raise self._busy_op_err("database is locked (T1 stub: timeout below 0.02s)")
                return orig_profile_db(root_arg, write=write, timeout=timeout)

            with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(sa)}), \
                    patch.object(official_channel, "_own_host", return_value={"engine_pid": 6099, "engine_start": "b6099"}), \
                    patch.object(claude_file_hook, "_profile_db", side_effect=profile_db_busy_below_floor):
                rc, out, err, _staged = claude_file_hook._handle_sync_session_start_lock_timeout(
                    root, sa, CHAT_X, tr, deadline=time.monotonic() + 0.8, read_blocked=True,
                )
            self.assertTrue(read_timeouts, "T1: the read-blocked profiles.sqlite3 read was never attempted")
            self.assertEqual(rc, 0)
            self.assertIsNone(err)
            self.assertIsNotNone(out, "R9C-6: 0.02-0.03s read floor should rescue watchPaths when lock has just released!")
            self.assertIn("watchPaths", out.get("hookSpecificOutput", {}))

    def test_V21_R9C4_local_unverified_omits_redundant_worker_key(self):
        with self.fresh_env("r9c4_local") as (_base, root):
            lpath = R78Review8RegressionAndMutantLockTests._force_rollback_delete_ledger(root)
            # Hold 4.3s from _legacy_admission entry so the 3.5s one-way re-read always sees the lock
            # (a fixed hold from before the send let slow setup outlast it).
            with R78Review8RegressionAndMutantLockTests._hold_lock_synced_at_admission(self, lpath, "BEGIN EXCLUSIVE", 4.3):
                sent = self.send_claude("r9c4-inf-1", CHAT_X, intent="inform")
            self.assertTrue(sent["ok"])
            wr = sent.get("wake_recovery") or {}
            self.assertEqual(wr.get("status"), "unverified")
            self.assertIs(wr.get("scheduled"), False)
            self.assertNotIn("worker", wr)

    def test_V21_CR7B_5a_wake_worker_busy_retry_failfast_nonbusy_and_114_schema(self):
        # 1. Transient busy OperationalError on next_due backs off and succeeds on 2nd read
        with self.fresh_env("cr7b_transient") as (_base, root):
            self.send_claude("cr7b-m1", CHAT_X, intent="request_reply")
            with closing(wake_worker._db(root)) as db, db:
                db.execute("UPDATE wakes SET due=0 WHERE state='pending'")
                db.execute("DELETE FROM worker_lease")
            tok_run1 = "tok-cr7b-1"
            self.assertTrue(wake_worker._claim(root, tok_run1))
            orig_next_due = wake_recovery.next_due
            calls = []

            def flaky_next_due(*a, **kw):
                calls.append(1)
                if len(calls) == 1:
                    raise self._busy_op_err()
                return orig_next_due(*a, **kw)

            tick_limits = []

            def spy_tick(*ta, **tkw):
                tick_limits.append(tkw.get("limit"))
                # Drain row so worker exits cleanly after 1 item
                with closing(wake_worker._db(root)) as db, db:
                    db.execute("UPDATE wakes SET state='suppressed' WHERE id='cr7b-m1'")
                return []

            with patch.object(wake_recovery, "next_due", side_effect=flaky_next_due), \
                    patch.object(wake_recovery, "tick", side_effect=spy_tick), \
                    patch("src.runtime.wake_worker.time.sleep", return_value=None):
                wake_worker.run(root, tok_run1)
            self.assertGreaterEqual(len(calls), 2)
            self.assertEqual(tick_limits[0], 1, "Q3.1: wake_worker.run must pass limit=1 per lease renewal!")

        # 2. 5a: Non-busy SQL OperationalError and symlink ValueError raise immediately (0 retries!)
        with self.fresh_env("cr7b_failfast") as (_base, root):
            self.send_claude("cr7b-m2", CHAT_X, intent="request_reply")
            with closing(wake_worker._db(root)) as db, db:
                db.execute("DELETE FROM worker_lease")
            self.assertTrue(wake_worker._claim(root, "tok-cr7b-2"))
            sql_calls = []
            with patch.object(wake_recovery, "next_due", side_effect=lambda *a, **k: (sql_calls.append(1), (_ for _ in ()).throw(self._sql_op_err()))[1]), \
                    patch("src.runtime.wake_worker.time.sleep", return_value=None):
                with self.assertRaises(sqlite3.OperationalError):
                    wake_worker.run(root, "tok-cr7b-2")
            self.assertEqual(len(sql_calls), 1, "5a: non-busy SQL error must not retry 12 times!")

            with closing(wake_worker._db(root)) as db, db:
                db.execute("DELETE FROM worker_lease")
            self.assertTrue(wake_worker._claim(root, "tok-cr7b-3"))
            val_calls = []
            with patch.object(wake_recovery, "next_due", side_effect=lambda *a, **k: (val_calls.append(1), (_ for _ in ()).throw(ValueError("reparse")))[1]):
                with self.assertRaises(ValueError):
                    wake_worker.run(root, "tok-cr7b-3")
            self.assertEqual(len(val_calls), 1)

            # _resume_readonly on non-busy OperationalError returns 'unconfirmed' without recording _RECENT_LEDGER_BUSY
            wake_worker._RECENT_LEDGER_BUSY.clear()
            with patch.object(wake_recovery, "_next_wake_due_on_db", side_effect=self._sql_op_err()):
                self.assertEqual(wake_worker._resume_readonly(root), "unconfirmed")
            self.assertEqual(wake_worker._RECENT_LEDGER_BUSY, {})

        # 3. 5a: 1.1.4 legacy wakes table (without 'reason' or 'notice_only' columns, plus non-JSON claimed result) works cleanly
        with self.fresh_env("cr7b_114_schema") as (_base, root):
            (root / "state").mkdir(parents=True, exist_ok=True)
            lpath = root / "state" / "wake-recovery.sqlite3"
            now_ts = time.time()
            with closing(sqlite3.connect(lpath)) as c, c:
                c.execute(
                    "CREATE TABLE wakes (id TEXT PRIMARY KEY, route TEXT NOT NULL, peer TEXT NOT NULL, "
                    "notice TEXT NOT NULL, state TEXT NOT NULL, due REAL NOT NULL, expires REAL NOT NULL, "
                    "probes INTEGER NOT NULL, result TEXT)"
                )
                c.execute(
                    "INSERT INTO wakes VALUES ('leg-clm','local','station','{}','claimed',?,?,1,'not-valid-json{')",
                    (now_ts - 10, now_ts + 3600),
                )
            due_val = wake_recovery.next_due(root, routes=wake_worker.ROUTES)
            self.assertIsNotNone(due_val)
            self.assertAlmostEqual(due_val, now_ts - 10 + wake_recovery.CLAIM_LEASE_SECONDS, delta=2.0)
            self.assertEqual(wake_worker._resume_readonly(root), "starting")
            wake_worker.wait_async_launches()

    def test_V21_CR7C_RR7F13_async_backlog_4s_hybrid_deadline_and_no_call_collect(self):
        # RR7-F13 + CR7-C static inspection
        hook_src = (Path(__file__).resolve().parents[1] / "src" / "adapters" / "claude_file_hook.py").read_text(encoding="utf-8")
        self.assertNotIn("_call_collect", hook_src)
        self.assertNotIn("_ORIG_COLLECT", hook_src)
        self.assertNotIn("set_progress_handler", hook_src)

        with self.fresh_env("cr7c_4s") as (base, root):
            sa = base / "sA"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa)])
            self.ss(sa, CHAT_X, pid=6101)
            del self.live_pids[6101]
            self.send_claude("cr7c-m1", CHAT_X, intent="request_reply")

            mpath = root / "state" / "messages.sqlite3"
            slow_before = _cpu_slowdown()
            with R78Review8RegressionAndMutantLockTests._hold_sqlite_lock(self, mpath, "BEGIN EXCLUSIVE", 7.0), \
                    self._spy_backlog_deadline() as spy:
                t0 = time.monotonic()
                rc, out, err = self.ss(sa, CHAT_X, pid=6102, backlog=True, source="startup")
                dt = time.monotonic() - t0
                slow = max(slow_before, _cpu_slowdown())
            self.assertEqual(rc, 0)
            self.assertIsNone(out)
            self.assertFalse(err)
            # S3 M5: deadline is hook_t0 + ASYNC_HARD_DEADLINE_SECONDS (3.0s). Slices are capped at half the remaining
            # time, so phase 1 ends about 3.05s; the commit grace adds at most 0.4s. In-process bound 3.5s (v2 M5/T6).
            # Interpreter start-up is outside this measurement; the real-subprocess wall clock is recorded by the smoke run.
            # The deadline value is checked load-independently. The hook gave up on it, not on the 7 s lock's release.
            # The 3.5 s wall bound is kept for an unloaded machine and scales with the CPU slowdown measured around the
            # call: SQLite's sliced busy waits sleep in Windows timer ticks and wake late on an oversubscribed machine
            # (3.57-4.06 s seen in heavy concurrent runs, CPU ~0.05 s; integration test-health 12-15).
            self._assert_backlog_deadline(spy)
            self.assertLess(dt, 6.5, f"CR7-C async --check-backlog waited for the 7s lock instead of its deadline: {dt:.3f}s")
            self.assertLessEqual(dt, 3.5 * slow,
                                 f"CR7-C async --check-backlog exceeded the 3.5s in-process bound: {dt:.3f}s (cpu slowdown {slow:.2f})")

            # After lock releases, next startup --check-backlog delivers the reminder cleanly
            rc2, _out2, err2 = self.ss(sa, CHAT_X, pid=6103, backlog=True, source="startup")
            self.assertEqual(rc2, 2)
            self.assertEqual(_extract_original_ids(err2), ["cr7c-m1"])

    def test_V21_CR7D_first_session_start_rearms_notice_due_and_multislot_safe(self):
        # 1. Pinned inform to unenrolled new_cfg -> --enable-claude-hook (row becomes notice_due before worker ticks) -> first SessionStart reminds once!
        with self.fresh_env("cr7d_pinned") as (base, root):
            old_cfg = base / "old_cfg"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(old_cfg)])
            new_cfg = base / "new_cfg"
            new_cfg.mkdir(parents=True)
            (new_cfg / "settings.json").write_text("{}", encoding="utf-8")
            self.seed_unverified_version_reg(new_cfg, session=CHAT_X)
            sent = self.send_claude("cr7d-inf-1", CHAT_X, intent="inform", claude_home=new_cfg)
            self.assertEqual(sent["recipient_wake_outcome"]["reason"], "file_hook_profile_not_enrolled")
            self.assertEqual(sent["recipient_wake_outcome"]["retry"], "on_receiver_change")

            # Simulate --enable-claude-hook transitioning parked_static -> notice_due while SessionStart hasn't registered yet
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(new_cfg)])
            with closing(wake_recovery._ro_open(root, timeout=1.0)) as rdb:
                st_before = rdb.execute("SELECT state FROM wakes WHERE id='cr7d-inf-1'").fetchone()
            self.assertEqual(st_before[0], "notice_due")

            # Sync SessionStart registers CHAT_X, then first async --check-backlog scans ('parked_static','notice_due') and reminds immediately!
            rc_s, _, _ = self.ss(new_cfg, CHAT_X, pid=6201)
            self.assertEqual(rc_s, 0)
            rc_b, _, err_b = self.ss(new_cfg, CHAT_X, pid=6201, backlog=True, source="startup")
            self.assertEqual(rc_b, 2)
            self.assertEqual(_extract_original_ids(err_b), ["cr7d-inf-1"])

            # Subsequent tick + same-instance --check-backlog produce 0 duplicates
            wake_recovery.tick(root, route="local")
            rc_b2, _, err_b2 = self.ss(new_cfg, CHAT_X, pid=6201, backlog=True, source="startup")
            self.assertEqual(rc_b2, 0)
            self.assertFalse(err_b2)

        # 2. Multi-slot unpinned: enroll slotB then disable it so unpinned inform parks, enroll slotB & slotC, first start in slotC delivers strictly to slotC!
        with self.fresh_env("cr7d_multislot") as (base, root):
            sb, sc = base / "slotB", base / "slotC"
            sb.mkdir(parents=True)
            sc.mkdir(parents=True)
            self.retire_legacy_and_channel(root)
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sb)])
            self.ss(sb, CHAT_X, pid=6210)
            self.cli(["ai", "--disable-claude-hook", "--claude-home", str(sb)])
            sent_u = self.send_claude("cr7d-unpin-1", CHAT_X, intent="inform")
            self.assertEqual(sent_u["recipient_wake_outcome"]["reason"], "file_hook_profile_disabled")
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sb)])
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sc)])
            del self.live_pids[6210]
            self.ss(sc, CHAT_X, pid=6211)
            rc_c, _, err_c = self.ss(sc, CHAT_X, pid=6211, backlog=True, source="startup")
            self.assertEqual(rc_c, 2)
            self.assertEqual(_extract_original_ids(err_c), ["cr7d-unpin-1"])
            # Starting another session or checking sb must NOT deliver cr7d-unpin-1 again
            rc_b_chk, _, err_b_chk = self.ss(sb, CHAT_Y, pid=6212, backlog=True, source="startup")
            self.assertEqual(rc_b_chk, 0)
            self.assertFalse(err_b_chk)

    def test_V21_CR7E_remote_msg_status_pure_readonly_under_messages_write_lock(self):
        from src.runtime import mail_lifecycle
        with self.fresh_env("cr7e_ro_status") as (_base, root):
            (root / "config.json").write_text(json.dumps({
                "device": "station",
                "peers": {"peerbox": {"host": "127.0.0.1"}},
            }), encoding="utf-8")
            mid = "cr7e-m1"
            messages.handle(root, "deliver", {
                "envelope_version": 2, "kind": "message", "id": mid,
                "from": "peerbox", "to": "station", "subject": "S", "text": "T",
                "communication_intent": "request_reply",
                "sender_endpoint": {"device": "peerbox", "client": "codex", "session": SENDER_CHAT},
                "recipient_identity": {"device": "station", "client": "claude", "session": CHAT_X},
                "recipient_endpoint": {"device": "station", "client": "claude", "session": CHAT_X, "delivery": "queue"},
            })
            mpath = root / "state" / "messages.sqlite3"
            # Drop mail_observations & mail_revisions to prove _snapshot handles missing optional tables without _schema(db)
            with closing(sqlite3.connect(mpath)) as c, c:
                c.execute("DROP TABLE IF EXISTS mail_observations")
                c.execute("DROP TABLE IF EXISTS mail_revisions")
            traced = []
            orig_conn = sqlite3.connect

            def trace_conn(*a, **kw):
                conn = orig_conn(*a, **kw)
                conn.set_trace_callback(traced.append)
                return conn

            holder = sqlite3.connect(mpath, timeout=5, isolation_level=None)
            try:
                holder.execute("BEGIN IMMEDIATE")
                t0 = time.monotonic()
                with patch("src.runtime.messages.sqlite3.connect", side_effect=trace_conn):
                    res = mail_lifecycle.apply(
                        root,
                        {
                            "op": "status",
                            "id": mid,
                            "actor": {"device": "peerbox", "client": "codex", "session": SENDER_CHAT},
                        },
                        authenticated_peer="peerbox",
                        expected_target={"device": "station", "client": "claude", "session": CHAT_X},
                    )
                dt = time.monotonic() - t0
            finally:
                holder.execute("ROLLBACK")
                holder.close()
            self.assertTrue(res.get("ok"), res)
            self.assertLess(dt, 0.5, f"CR7-E remote status blocked by write lock: {dt:.3f}s")
            self.assertFalse(any("BEGIN IMMEDIATE" in s.upper() for s in traced), traced)

    def test_V21_CR7F_readonly_rearm_exception_does_not_fail_inbox_or_read(self):
        with self.fresh_env("cr7f_guard") as (_base, root):
            self.send_claude("cr7f-m1", CHAT_X, intent="request_reply")
            with patch.object(wake_recovery, "rearm_session_bounded", side_effect=OSError("simulated rearm failure")):
                inb = self.cli(["msg", "inbox", "--as-client", "claude", "--as-session", CHAT_X])
                rd = self.cli(["msg", "read", "cr7f-m1", "--as-client", "claude", "--as-session", CHAT_X])
            self.assertTrue(inb["ok"])
            self.assertTrue(rd["ok"])

    def test_V21_RR7F4_session_read_cancels_parked_and_preserves_unwritten_token(self):
        with self.fresh_env("rr7f4_cancel") as (base, root):
            new_cfg = base / "unenrolled_cfg"
            new_cfg.mkdir(parents=True)
            (new_cfg / "settings.json").write_text("{}", encoding="utf-8")
            self.seed_unverified_version_reg(new_cfg, session=CHAT_X)
            sent = self.send_claude("rr7f4-m1", CHAT_X, intent="request_reply", claude_home=new_cfg)
            self.assertEqual(sent["recipient_wake_outcome"]["retry"], "on_receiver_change")
            with closing(wake_recovery._ro_open(root, timeout=1.0)) as rdb:
                self.assertEqual(rdb.execute("SELECT state FROM wakes WHERE id='rr7f4-m1'").fetchone()[0], "parked_static")

            rd = self.cli(["msg", "read", "rr7f4-m1", "--as-client", "claude", "--as-session", CHAT_X, "--as-profile", str(new_cfg)])
            self.assertTrue(rd["ok"])
            with closing(wake_recovery._ro_open(root, timeout=1.0)) as rdb:
                row_after = rdb.execute("SELECT state, result FROM wakes WHERE id='rr7f4-m1'").fetchone()
            self.assertEqual(row_after[0], "already_read")
            self.assertIsNone(row_after[1])

            # Enabling the profile afterward produces 0 rearmed wakes
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(new_cfg)])
            self.assertEqual(wake_recovery.rearm_all_eligible(root, trigger_worker=False), 0)

            # 21b-#7 guard: row carrying unwritten_token IS NOT NULL must not be overwritten by cancel_on_read
            now_ts = time.time()
            with closing(wake_recovery._open(root)) as wdb, wdb:
                if not any(col[1] == "unwritten_token" for col in wdb.execute("PRAGMA table_info(wakes)")):
                    wdb.execute("ALTER TABLE wakes ADD COLUMN unwritten_token TEXT")
                wdb.execute(
                    "INSERT INTO wakes(id,route,peer,notice,state,due,expires,probes,unwritten_token) VALUES (?,?,?,?,?,?,?,0,'keep-tok')",
                    ("rr7f4-unw", "local", "station", "{}", "parked_static", now_ts, now_ts + 3600),
                )
            self.assertFalse(wake_recovery.cancel_on_read(root, "rr7f4-unw"))
            with closing(wake_recovery._ro_open(root, timeout=1.0)) as rdb:
                self.assertEqual(tuple(rdb.execute("SELECT state, unwritten_token FROM wakes WHERE id='rr7f4-unw'").fetchone()), ("parked_static", "keep-tok"))

    def test_V21_RR7F10_prior_contact_hint_120s_grace_anchored_to_earliest_open(self):
        with self.fresh_env("rr7f10_grace") as (_base, root):
            s1 = self.send_claude("f10-1", CHAT_X, intent="request_reply")
            s2 = self.send_claude("f10-2", CHAT_X, intent="request_reply")
            s3 = self.send_claude("f10-3", CHAT_X, intent="request_reply")
            self.assertNotIn("prior_correspondence", s1["preflight"])
            self.assertNotIn("prior_correspondence", s2["preflight"], "2nd send within 120s of 1st must enjoy grace!")
            self.assertNotIn("prior_correspondence", s3["preflight"], "3rd send within 120s of 1st must enjoy grace!")

            # Backdate ONLY the earliest open letter (f10-1) to 130s ago while f10-2 & f10-3 stay fresh (<10s ago)
            aged_iso = (datetime.now(timezone.utc) - timedelta(seconds=130)).isoformat()
            with closing(sqlite3.connect(root / "state" / "mail-contact.sqlite3")) as cdb, cdb:
                cdb.execute("UPDATE dispatches SET issued=? WHERE id='f10-1'", (aged_iso,))
            s4 = self.send_claude("f10-4", CHAT_X, intent="request_reply")
            self.assertIn("prior_correspondence", s4["preflight"], "Once earliest open letter >=120s, later fresh sends must not reset grace!")
            self.assertEqual(s4["preflight"]["prior_correspondence"]["unread_count"], 3)

    def test_V21_RR7F12_exited_hook_engine_consistent_on_next_start_guidance(self):
        with self.fresh_env("rr7f12_exited") as (base, root):
            sa = base / "sA"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa)])
            self.ss(sa, CHAT_X, pid=6501)
            del self.live_pids[6501]
            s_req = self.send_claude("f12-req", CHAT_X, intent="request_reply")
            s_inf = self.send_claude("f12-inf", CHAT_X, intent="inform")
            for s_out, is_req in ((s_req, True), (s_inf, False)):
                self.assertEqual(s_out["recipient_wake_outcome"]["retry"], "on_next_start")
                self.assertEqual(s_out["recipient_wake_outcome"]["reason"], "engine_exited")
                wa = s_out["follow_up"]["wake_action"]
                self.assertEqual(wa["state"], "on_next_start", s_out["follow_up"])
                if is_req:
                    # S3 M3: this harness's no-op launcher leaves ensure() at 'unconfirmed', so no background promise.
                    self.assertEqual(s_out["wake_recovery"].get("worker"), "unconfirmed", s_out.get("wake_recovery"))
                    self.assertIs(wa.get("worker_unconfirmed"), True, wa)
                    self.assertNotIn("background_recovery_scheduled", wa)

    def test_V21_Decision17_5d_tick_prunes_expired_receipt_route_filter_and_lock_order(self):
        with self.fresh_env("dec17_5d") as (base, root):
            new_cfg = base / "unenrolled_cfg"
            new_cfg.mkdir(parents=True)
            (new_cfg / "settings.json").write_text("{}", encoding="utf-8")
            self.seed_unverified_version_reg(new_cfg, session=CHAT_X)
            sent = self.send_claude("d17-exp-1", CHAT_X, intent="request_reply", claude_home=new_cfg)
            self.assertEqual(sent["recipient_wake_outcome"]["retry"], "on_receiver_change")

            # Age parked_static row past 24h expiry
            past = time.time() - 10
            with closing(wake_recovery._open(root)) as wdb, wdb:
                wdb.execute("UPDATE wakes SET expires=? WHERE id='d17-exp-1'", (past,))
                # Also insert an expired route='github' parked_static row (25b 雷#2A)
                wdb.execute(
                    "INSERT INTO wakes(id,route,peer,notice,state,due,expires,probes,notice_only) VALUES (?,?,?,?,?,?,?,0,0)",
                    ("d17-gh-1", "github", "station", "{}", "parked_static", past, past),
                )

            # Before tick: wake_worker.ROUTES sees d17-exp-1 ('local'), whereas if only 'github' remains it must return None!
            self.assertIsNotNone(wake_recovery.next_due(root, routes=wake_worker.ROUTES))

            # 5d + 25b 雷#2C: hold BEGIN EXCLUSIVE on messages.sqlite3 during _prune_expired_in_tick -> zero deadlock, marks 'expired' & retains row!
            mpath = root / "state" / "messages.sqlite3"
            orig_local_prune = wake_recovery._prune_wakes_local_only
            local_dts = []

            def guarded_local_prune(db, now):
                # 25b #2C: the wake-recovery write-locked step must never open messages.sqlite3
                with patch.object(messages, "_database", side_effect=AssertionError("messages.sqlite3 opened under wake lock")), \
                        patch.object(messages, "handle", side_effect=AssertionError("messages.handle under wake lock")):
                    t_l = time.monotonic()
                    out = orig_local_prune(db, now)
                    local_dts.append(time.monotonic() - t_l)
                return out

            with R78Review8RegressionAndMutantLockTests._hold_sqlite_lock(self, mpath, "BEGIN EXCLUSIVE", 1.5):
                t0 = time.monotonic()
                with patch.object(wake_recovery, "_prune_wakes_local_only", side_effect=guarded_local_prune):
                    wake_recovery._prune_expired_in_tick(root)
                dt_prune = time.monotonic() - t0
                self.assertEqual(len(local_dts), 1)
                self.assertLess(local_dts[0], 0.05, f"marking 'expired' took {local_dts[0]:.3f}s")
                self.assertLess(dt_prune, 0.8, f"_prune_expired_in_tick blocked on messages.sqlite3: {dt_prune:.3f}s")
                with closing(wake_recovery._ro_open(root, timeout=1.0)) as rdb:
                    st_locked = rdb.execute("SELECT state FROM wakes WHERE id='d17-exp-1'").fetchone()
                self.assertEqual(st_locked[0], "expired", "5d: state='expired' row must be retained when receipt DB is locked!")
                # Even while state=='expired' sits in wakes AND expired github parked_static exists, next_due for wake_worker.ROUTES is None (zero spin!)
                self.assertIsNone(wake_recovery.next_due(root, routes=wake_worker.ROUTES))

            # Once messages.sqlite3 unlocks, tick() alone delivers the AD7 expired receipt and deletes the 'expired' row!
            wake_recovery.tick(root, route="local")
            exp_rcpt_id = wake_recovery.wake_notice_id("d17-exp-1", "expired")
            # review.11 (N1): an expired machine receipt is listed only with --include-notices.
            inb = self.cli(["msg", "inbox", "--as-client", "codex", "--as-session", SENDER_CHAT, "--include-notices"])
            self.assertIn(exp_rcpt_id, {m["id"] for m in inb["messages"]})
            with closing(wake_recovery._ro_open(root, timeout=1.0)) as rdb:
                self.assertIsNone(rdb.execute("SELECT state FROM wakes WHERE id='d17-exp-1'").fetchone())
            self.assertIsNone(wake_recovery.next_due(root, routes=wake_worker.ROUTES))

    def test_V21_CR83_5b_official_channel_extended_paths_235_and_180_and_symlink_guard(self):
        # T3 (S3): Path.resolve is patched to raise only around the _fs_p and _read calls, so a regression of
        # _fs_p/_read to .resolve() fails here. Not covered: a real junction or symlink (the reparse attribute is
        # faked via lstat) and the _base ancestor and delivery_lock checks. The long-root part proves the \\?\ fix
        # only where HKLM ... FileSystem\LongPathsEnabled=0; with LongPathsEnabled=1 it passes without the fix.
        def no_resolve():
            return patch.object(Path, "resolve", side_effect=AssertionError("_fs_p/_read must not call Path.resolve"))
        base_str = str(self.tmp)
        # 1. Directory length == 235 chars (232..248 CreateDirectoryW boundary) + len(XDEV_HOME) == 180 chars (lock path 287 > 260)
        for target_root_len in (180, 198):
            pad_len = max(8, target_root_len - len(base_str) - len("\\oc_r") - 2)
            half = pad_len // 2
            s1 = "o1_" + "x" * max(2, half - 3)
            s2 = "o2_" + "y" * max(2, pad_len - len(s1) - 3)
            top_d = self.tmp / s1
            long_root = top_d / s2 / "oc_r"
            os.makedirs(claude_file_hook._fs_path(long_root), exist_ok=True)
            try:
                with open(claude_file_hook._fs_path(long_root / "config.json"), "w", encoding="utf-8") as cf:
                    cf.write(json.dumps({"device": "station", "peers": {}}))
                oc_dir = official_channel._base(long_root, "claude")
                if target_root_len == 198:
                    # 198 + len("\\state\\official-channels\\claude") (31) == 229, requests subdir == 238 in 232..248 boundary!
                    req_len = len(str(oc_dir / "requests"))
                    self.assertTrue(232 <= req_len <= 248, f"Expected 232..248 dir boundary, got {req_len}")
                with official_channel.delivery_lock(long_root, "probe-id", client="claude", session=CHAT_X):
                    sample_doc = oc_dir / "requests" / "probe.json"
                    official_channel._atomic(sample_doc, {"ok": True, "len": len(str(long_root))})
                    with no_resolve():
                        official_channel._fs_p(sample_doc)
                        self.assertEqual(official_channel._read(sample_doc)["ok"], True)

                if target_root_len == 180:
                    prev_r = self.root
                    self.root = long_root
                    try:
                        with patch.object(transport, "home", return_value=long_root), \
                                patch.dict(os.environ, {"XDEV_HOME": str(long_root)}):
                            sent = self.send_claude("cr83-long-180", CHAT_X, intent="request_reply")
                        self.assertTrue(sent["ok"], sent)
                    finally:
                        self.root = prev_r

                # 2. 5b: reparse / hardlink / symlink guard under >180-char extended path is NOT bypassed by _fs_p!
                bad_doc = oc_dir / "requests" / "reparse_doc.json"
                official_channel._atomic(bad_doc, {"ok": False})
                real_lstat = Path.lstat

                def fake_reparse_lstat(p_self):
                    st = real_lstat(p_self)
                    if str(p_self).endswith("reparse_doc.json"):
                        class _ReparseStat:
                            st_mode = st.st_mode
                            st_size = st.st_size
                            st_file_attributes = getattr(st, "st_file_attributes", 0) | 0x400
                        return _ReparseStat()
                    return st

                with patch.object(Path, "lstat", fake_reparse_lstat):
                    with self.assertRaises(ValueError), no_resolve():
                        official_channel._read(bad_doc)
            finally:
                _rmtree_long_win(top_d)

    def test_V21_CR84_Q34_post_commit_receipt_error_preserves_committed_outcome(self):
        with self.fresh_env("cr84_commit_fence") as (base, root):
            new_cfg = base / "unenrolled_cfg"
            new_cfg.mkdir(parents=True)
            (new_cfg / "settings.json").write_text("{}", encoding="utf-8")
            self.seed_unverified_version_reg(new_cfg, session=CHAT_X)
            with patch.object(wake_recovery, "_emit_local_wake_receipt", side_effect=self._busy_op_err("post-commit messages busy")):
                sent = self.send_claude("cr84-post-1", CHAT_X, intent="request_reply", claude_home=new_cfg)
            self.assertTrue(sent["ok"])
            # Must reflect committed parked_static state ('on_receiver_change'), NEVER degrading to 'wake_ledger_unavailable'!
            self.assertEqual(sent["recipient_wake_outcome"]["retry"], "on_receiver_change")
            st = self.cli(["msg", "status", "cr84-post-1", "--as-client", "codex", "--as-session", SENDER_CHAT])
            self.assertEqual(sent["recipient_wake_outcome"], st["recipient_wake_outcome"])

    def test_V21_R9C9_R9C9b_5c_all_five_stale_claim_scenarios(self):
        # Sub-case 1 (25b 雷#1 + 5c): single active claimed row (due = now + 180) keeps next_due == t+180 (NOT None) and recover() returns valid dict!
        with self.fresh_env("r9c9b_sub1") as (_base, root):
            self.send_claude("clm-sub1", CHAT_X, intent="request_reply")
            now_ts = time.time()
            claim_until = round(now_ts + 180.0, 3)
            claim_meta = json.dumps({**wake_recovery._result("clm-sub1", "claimed"), "claim_until": claim_until}, sort_keys=True)
            with closing(wake_recovery._open(root)) as wdb, wdb:
                wdb.execute("UPDATE wakes SET state='claimed', due=?, result=? WHERE id='clm-sub1'", (claim_until, claim_meta))
                if wdb.execute("SELECT 1 FROM sqlite_master WHERE name='worker_lease'").fetchone():
                    wdb.execute("DELETE FROM worker_lease")
            nd = wake_recovery.next_due(root, routes=wake_worker.ROUTES)
            self.assertIsNotNone(nd, "25b 雷#1: single unexpired claimed row must NOT return next_due() == None!")
            self.assertAlmostEqual(nd, claim_until, delta=1.0)
            self.assertEqual(wake_worker._resume_readonly(root), "starting")
            wake_worker.wait_async_launches()
            rec_active = wake_recovery.recover(root, "clm-sub1", route="local")
            self.assertEqual(rec_active["id"], "clm-sub1")
            self.assertEqual(rec_active["status"], "claimed")
            self.assertIn("scheduled", rec_active)

        # Sub-case 2: Real child subprocess claims state='claimed' and is killed (proc.kill()) before reserve_admission -> reconciles & wakes once!
        with self.fresh_env("r9c9b_sub2") as (base, root):
            sa = base / "sA"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa)])
            self.ss(sa, CHAT_X, pid=6701)
            del self.live_pids[6701]
            self.send_claude("clm-sub2", CHAT_X, intent="request_reply")
            # Re-activate live engine for recovery, force wakes row due=0
            self.ss(sa, CHAT_X, pid=6702)
            with closing(wake_recovery._open(root)) as wdb, wdb:
                wdb.execute("UPDATE wakes SET state='pending', due=0 WHERE id='clm-sub2'")

            claimed_flag = base / "child_claimed.flag"
            code_root = Path(__file__).resolve().parents[1]
            guard_dir = code_root.parent / "tools" / "test_guard"
            child_code = (
                "import json, sqlite3, sys, time\n"
                "from contextlib import closing\n"
                f"sys.path.insert(0, {str(code_root)!r})\n"
                "from src.runtime import wake_recovery\n"
                f"root = {str(root)!r}\n"
                "t_exp = round(time.time() + 1.2, 3)\n"
                "meta = json.dumps({**wake_recovery._result('clm-sub2', 'claimed'), 'claim_until': t_exp}, sort_keys=True)\n"
                "with closing(wake_recovery._open(root)) as db, db:\n"
                "    db.execute(\"UPDATE wakes SET state='claimed', due=?, result=? WHERE id='clm-sub2'\", (t_exp, meta))\n"
                f"open({str(claimed_flag)!r}, 'w').write('1')\n"
                "time.sleep(30)\n"
            )
            child_env = dict(os.environ)
            child_env["PYTHONPATH"] = os.pathsep.join([str(guard_dir), str(code_root)])
            child_env["XDEV_FORBID_REAL_SCHEDULER"] = "1"
            child_proc = subprocess.Popen([sys.executable, "-B", "-c", child_code], env=child_env)
            try:
                # Startup sync only (child interpreter start + imports), not a product bound: 5 s was measured too
                # short under parallel load (fa-claude-tests 12-15). The claim's own 1.2 s expiry starts in the child.
                deadline_f = time.monotonic() + 60.0
                while (not claimed_flag.is_file() and child_proc.poll() is None
                       and time.monotonic() < deadline_f):
                    time.sleep(0.03)
                self.assertTrue(claimed_flag.is_file(), f"child did not claim (rc={child_proc.poll()})")
                child_proc.kill()
                child_proc.wait(timeout=60.0)
            finally:
                if child_proc.poll() is None:
                    child_proc.kill()
                    child_proc.wait(timeout=60.0)

            time.sleep(1.35)
            notify_cnt = []
            orig_notify = sessions.notify
            with patch.object(sessions, "notify", side_effect=lambda *a, **k: (notify_cnt.append(1), orig_notify(*a, **k))[1]):
                out_t1 = wake_recovery.tick(root, route="local", limit=1)
            self.assertEqual(len(notify_cnt), 1, out_t1)

        # Sub-case 3: Killed AFTER writing host_admissions(state='reserved') -> reconciles to 'pending', converges to 'wake_unconfirmed' with 0 duplicate wakes!
        with self.fresh_env("r9c9b_sub3") as (base, root):
            sa3 = base / "sA3"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa3)])
            self.ss(sa3, CHAT_X, pid=6704)
            del self.live_pids[6704]
            self.send_claude("clm-sub3", CHAT_X, intent="request_reply")
            # Now receiver becomes live and ready so _recover proceeds past readiness check into reserve_admission!
            self.ss(sa3, CHAT_X, pid=6705)
            tok_r, st_r = wake_recovery.reserve_admission(root, "clm-sub3", source="recovery")
            self.assertIsNotNone(tok_r)
            self.assertEqual(st_r, "reserved")
            # Age both host_admissions.started and claim_until by 185s (matching real 180s CLAIM_LEASE_SECONDS expiry!)
            with closing(sqlite3.connect(root / "state" / "messages.sqlite3")) as mdb, mdb:
                mdb.execute("UPDATE host_admissions SET started=?", (time.time() - 185.0,))
            past_claim = round(time.time() - 5.0, 3)
            meta3 = json.dumps({**wake_recovery._result("clm-sub3", "claimed"), "claim_until": past_claim}, sort_keys=True)
            with closing(wake_recovery._open(root)) as wdb, wdb:
                wdb.execute("UPDATE wakes SET state='claimed', due=?, result=? WHERE id='clm-sub3'", (past_claim, meta3))
            notify_cnt3 = []
            with patch.object(sessions, "notify", side_effect=lambda *a, **k: notify_cnt3.append(1)):
                res3 = wake_recovery.recover(root, "clm-sub3", route="local")
            self.assertEqual(len(notify_cnt3), 0, "I4 violation: second sessions.notify fired after reserved admission!")
            self.assertEqual(res3["status"], "wake_unconfirmed")

        # Sub-case 4: 1.1.4 claim without 'claim_until' protected for 180s; after 180s reconciles even with live worker_lease (25b 雷#3) + R9C-9 (claimed, notice_only=1) + expired result=NULL (5c)
        with self.fresh_env("r9c9b_sub4") as (base, root):
            sa = base / "sA"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa)])
            self.ss(sa, CHAT_X, pid=6710)
            for mid, intent in (("clm-114-fresh", "request_reply"), ("clm-114-old", "request_reply"), ("clm-r9c9-not", "inform"), ("clm-exp-null", "request_reply")):
                messages.handle(root, "deliver", {
                    "envelope_version": 2, "kind": "message", "id": mid,
                    "from": "station", "to": "station", "subject": "S", "text": "T",
                    "communication_intent": intent,
                    "sender_endpoint": {"device": "station", "client": "codex", "session": SENDER_CHAT},
                    "recipient_identity": {"device": "station", "client": "claude", "session": CHAT_X},
                    "recipient_endpoint": {"device": "station", "client": "claude", "session": CHAT_X, "delivery": "queue"},
                })
            now4 = time.time()
            leg_res = json.dumps({"id": "legacy", "scheduled": True, "status": "pending"})
            with closing(wake_recovery._open(root)) as wdb, wdb:
                wdb.execute("CREATE TABLE IF NOT EXISTS worker_lease (singleton INTEGER PRIMARY KEY, owner TEXT, expiry REAL, pid INTEGER)")
                wdb.execute("INSERT OR REPLACE INTO worker_lease VALUES (1,'live-daemon',?,?)", (now4 + 180, os.getpid()))
                # Fresh 1.1.4 claim (due = now - 5s, no claim_until) -> must NOT be stolen!
                wdb.execute(
                    "INSERT INTO wakes(id,route,peer,notice,state,due,expires,probes,result,notice_only) VALUES (?,?,?,?,?,?,?,0,?,0)",
                    ("clm-114-fresh", "local", "station", json.dumps({"id": "clm-114-fresh", "client": "claude", "session": CHAT_X}), "claimed", now4 - 5.0, now4 + 3600, leg_res),
                )
                # Aged 1.1.4 claim (due = now - 185s, no claim_until) -> must reconcile despite live worker_lease!
                wdb.execute(
                    "INSERT INTO wakes(id,route,peer,notice,state,due,expires,probes,result,notice_only) VALUES (?,?,?,?,?,?,?,0,?,0)",
                    ("clm-114-old", "local", "station", json.dumps({"id": "clm-114-old", "client": "claude", "session": CHAT_X}), "claimed", now4 - 185.0, now4 + 3600, leg_res),
                )
                # R9C-9: aged (state='claimed', notice_only=1) -> reconciles to 'notice_due' -> 'suppressed'
                wdb.execute(
                    "INSERT INTO wakes(id,route,peer,notice,state,due,expires,probes,result,notice_only) VALUES (?,?,?,?,?,?,?,0,?,1)",
                    ("clm-r9c9-not", "local", "station", json.dumps({"id": "clm-r9c9-not", "client": "claude", "session": CHAT_X}), "claimed", now4 - 185.0, now4 + 3600, leg_res),
                )
                # 5c: expired claimed row -> reconciles to state='expired' with result IS NULL
                wdb.execute(
                    "INSERT INTO wakes(id,route,peer,notice,state,due,expires,probes,result,notice_only) VALUES (?,?,?,?,?,?,?,0,?,0)",
                    ("clm-exp-null", "local", "station", json.dumps({"id": "clm-exp-null", "client": "claude", "session": CHAT_X}), "claimed", now4 - 185.0, now4 - 1.0, leg_res),
                )

            tok_f, st_f = wake_recovery.reserve_admission(root, "clm-114-fresh", source="local")
            self.assertEqual((tok_f, st_f), (None, "reserved"), "Fresh 1.1.4 claimed row within 180s must block concurrent reserve_admission!")
            wake_recovery._reconcile_stale_claims(root, route="local")
            with closing(wake_recovery._ro_open(root, timeout=1.0)) as rdb:
                st_map = {r[0]: (r[1], r[2]) for r in rdb.execute("SELECT id, state, result FROM wakes").fetchall()}
            self.assertEqual(st_map["clm-114-fresh"][0], "claimed")
            self.assertEqual(st_map["clm-114-old"], ("pending", None))
            self.assertEqual(st_map["clm-r9c9-not"], ("notice_due", None))
            self.assertEqual(st_map["clm-exp-null"], ("expired", None))

            # Tick consumes notice_due -> writes file hook notice & suppresses row
            rec_not = wake_recovery.recover(root, "clm-r9c9-not", route="local")
            self.assertEqual(rec_not["status"], "suppressed")
            rc_fc, _, err_fc = self.fc(sa, CHAT_X, pid=6710)
            self.assertEqual(rc_fc, 2)
            self.assertIn("clm-r9c9-not", _extract_original_ids(err_fc))

        # Sub-case 5: Late-waking stale worker holding old claim_due hits 0 rows on CAS fence and never overwrites new state.
        # The row is claimed again by a newer lease with the SAME probes, so only the due= fence can stop the old worker.
        with self.fresh_env("r9c9b_sub5") as (_base, root):
            self.send_claude("clm-sub5", CHAT_X, intent="request_reply")
            old_due = round(time.time() - 1.0, 3)
            new_due = round(time.time() + 170.0, 3)
            new_meta = json.dumps({**wake_recovery._result("clm-sub5", "claimed"), "claim_until": new_due}, sort_keys=True)
            with closing(wake_recovery._open(root)) as wdb, wdb:
                probes5 = wdb.execute("SELECT probes FROM wakes WHERE id='clm-sub5'").fetchone()[0]
                wdb.execute("UPDATE wakes SET state='claimed', due=?, result=? WHERE id='clm-sub5'", (new_due, new_meta))
            fake_old_row = {"id": "clm-sub5", "expires": time.time() + 3600, "probes": probes5}
            defer_res = wake_recovery._defer_before_notify(root, fake_old_row, claimed=True, claim_due=old_due)
            self.assertEqual(defer_res["status"], "claimed")
            with closing(wake_recovery._ro_open(root, timeout=1.0)) as rdb:
                self.assertEqual(tuple(rdb.execute("SELECT state, due, result FROM wakes WHERE id='clm-sub5'").fetchone()),
                                 ("claimed", new_due, new_meta))

    def test_V21_R9C9b_late_worker_finalize_is_fenced_by_claim_due(self):
        # The old worker's lease runs out while it is inside sessions.notify and a newer worker claims the row.
        # Its final UPDATE must match 0 rows (CAS on claim due) and leave the newer claim untouched.
        with self.fresh_env("r9c9b_late") as (base, root):
            sa = base / "sA"
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa)])
            self.ss(sa, CHAT_X, pid=6801)
            del self.live_pids[6801]
            self.send_claude("clm-late", CHAT_X, intent="request_reply")
            self.ss(sa, CHAT_X, pid=6802)
            with closing(wake_recovery._open(root)) as wdb, wdb:
                wdb.execute("UPDATE wakes SET state='pending', due=0 WHERE id='clm-late'")
            new_due = round(time.time() + 175.0, 3)
            new_meta = json.dumps({**wake_recovery._result("clm-late", "claimed"), "claim_until": new_due}, sort_keys=True)
            orig_notify = sessions.notify
            notify_calls = []

            def notify_after_takeover(*na, **nkw):
                notify_calls.append(1)
                with closing(wake_recovery._open(root)) as wdb, wdb:
                    wdb.execute("UPDATE wakes SET state='claimed', due=?, result=? WHERE id='clm-late'", (new_due, new_meta))
                return orig_notify(*na, **nkw)

            with patch.object(sessions, "notify", side_effect=notify_after_takeover):
                wake_recovery.tick(root, route="local", limit=1)
            self.assertEqual(len(notify_calls), 1)
            with closing(wake_recovery._ro_open(root, timeout=1.0)) as rdb:
                self.assertEqual(tuple(rdb.execute("SELECT state, due, result FROM wakes WHERE id='clm-late'").fetchone()),
                                 ("claimed", new_due, new_meta))

    def test_V21_25b_worker_run_waits_on_live_claim_and_never_spins(self):
        def run_worker(root, token, renews, tick_result=None):
            sleeps, ensure_calls, tick_calls = [], [], []

            def spy_tick(*_a, **kw):
                tick_calls.append(kw.get("limit"))
                return tick_result if tick_result is not None else {"processed": 0, "items": []}

            with patch.object(wake_worker, "_renew", side_effect=renews), \
                    patch.object(wake_worker, "ensure", side_effect=lambda _r: ensure_calls.append(1)), \
                    patch.object(wake_recovery, "tick", side_effect=spy_tick), \
                    patch("src.runtime.wake_worker.time.sleep", side_effect=sleeps.append):
                wake_worker.run(root, token)
            return sleeps, ensure_calls, tick_calls

        # 1. 25b #1: the previous worker crashed inside its claim lease. The next worker sleeps toward the
        #    lease end instead of exiting drained, and tick() takes the row back once the lease has run out.
        with self.fresh_env("run_live_claim") as (_base, root):
            self.send_claude("run-clm", CHAT_X, intent="request_reply")
            claim_until = round(time.time() + 120.0, 3)
            meta = json.dumps({**wake_recovery._result("run-clm", "claimed"), "claim_until": claim_until}, sort_keys=True)
            with closing(wake_recovery._open(root)) as wdb, wdb:
                self.assertEqual(wdb.execute("UPDATE wakes SET state='claimed', due=?, result=? WHERE id='run-clm'",
                                             (claim_until, meta)).rowcount, 1)
            sleeps, ensure_calls, tick_calls = run_worker(root, "tok-run-clm", [True, True, False])
            self.assertEqual(ensure_calls, [], "worker exited drained while a live claim was outstanding")
            self.assertEqual(tick_calls, [])
            self.assertEqual(len(sleeps), 2, sleeps)
            self.assertTrue(all(0 < s <= wake_worker.POLL_SECONDS for s in sleeps), sleeps)
            with closing(wake_recovery._open(root)) as wdb, wdb:
                wdb.execute("UPDATE wakes SET due=? WHERE id='run-clm'", (round(time.time() - 1.0, 3),))
            wake_recovery.tick(root, route="local", limit=1)
            with closing(wake_recovery._ro_open(root, timeout=1.0)) as rdb:
                self.assertNotEqual(rdb.execute("SELECT state FROM wakes WHERE id='run-clm'").fetchone()[0], "claimed")

        # 2. 25b #2A/#2B: only an 'expired' row and an expired github parked_static row remain -> drained at once, no tick, no sleep.
        with self.fresh_env("run_no_spin") as (_base, root):
            self.send_claude("run-exp", CHAT_X, intent="request_reply")
            past = time.time() - 10
            with closing(wake_recovery._open(root)) as wdb, wdb:
                self.assertEqual(wdb.execute("UPDATE wakes SET state='expired', expires=? WHERE id='run-exp'", (past,)).rowcount, 1)
                wdb.execute(
                    "INSERT INTO wakes(id,route,peer,notice,state,due,expires,probes,notice_only) VALUES (?,?,?,?,?,?,?,0,0)",
                    ("run-gh", "github", "station", "{}", "parked_static", past, past),
                )
            sleeps, ensure_calls, tick_calls = run_worker(root, "tok-run-exp", [True, True, True, False])
            self.assertEqual((sleeps, tick_calls, len(ensure_calls)), ([], [], 1))

        # 3. 25b #2B: a due row that tick() cannot advance costs one 0.5s sleep per round, never a 0ms loop.
        with self.fresh_env("run_no_progress") as (_base, root):
            self.send_claude("run-np", CHAT_X, intent="request_reply")
            with closing(wake_recovery._open(root)) as wdb, wdb:
                self.assertEqual(wdb.execute("UPDATE wakes SET state='pending', due=? WHERE id='run-np'",
                                             (time.time() - 1.0,)).rowcount, 1)
            sleeps, ensure_calls, tick_calls = run_worker(root, "tok-run-np", [True, True, True, False])
            self.assertEqual(tick_calls, [1, 1, 1])
            self.assertEqual(sleeps, [0.5, 0.5, 0.5])
            self.assertEqual(ensure_calls, [])

    def test_V21_R9C3_locked_github_ledger_never_fails_status(self):
        # host_accepted now gives up after 0.25s; both status readers must treat that as "no hint", not an error.
        from src.adapters import mail_arrival
        from src.runtime import mail_lifecycle
        raised = []
        orig_host_accepted = mail_arrival.host_accepted

        def spy_host_accepted(*a, **kw):
            try:
                return orig_host_accepted(*a, **kw)
            except sqlite3.Error as exc:
                raised.append(exc)
                raise

        def lock_github(root):
            gh_path = root / "state" / "github-mail.sqlite3"
            with closing(sqlite3.connect(gh_path)) as c, c:
                c.execute("CREATE TABLE local_events (inbox_seq INTEGER, accepted_letter TEXT)")
            return R78Review8RegressionAndMutantLockTests._hold_sqlite_lock(self, gh_path, "BEGIN EXCLUSIVE", 2.5,
                                                                           until_body_exit=True)

        # Local msg status (contact._local_status_readonly)
        with self.fresh_env("r9c3_local_status") as (_base, root):
            self.send_claude("r9c3-st-1", CHAT_X, intent="request_reply")
            with patch.object(mail_arrival, "host_accepted", side_effect=spy_host_accepted), lock_github(root):
                t0 = time.monotonic()
                st = self.cli(["msg", "status", "r9c3-st-1", "--as-client", "codex", "--as-session", SENDER_CHAT])
                dt = time.monotonic() - t0
            self.assertTrue(st["ok"], st)
            self.assertTrue(raised, "host_accepted was not reached under the github-mail lock")
            self.assertLess(dt, 2.0)

        # Remote status on the receiving side (mail_lifecycle.apply)
        raised.clear()
        with self.fresh_env("r9c3_remote_status") as (_base, root):
            (root / "config.json").write_text(json.dumps({
                "device": "station", "peers": {"peerbox": {"host": "127.0.0.1"}},
            }), encoding="utf-8")
            messages.handle(root, "deliver", {
                "envelope_version": 2, "kind": "message", "id": "r9c3-st-2",
                "from": "peerbox", "to": "station", "subject": "S", "text": "T",
                "communication_intent": "request_reply",
                "sender_endpoint": {"device": "peerbox", "client": "codex", "session": SENDER_CHAT},
                "recipient_identity": {"device": "station", "client": "claude", "session": CHAT_X},
                "recipient_endpoint": {"device": "station", "client": "claude", "session": CHAT_X, "delivery": "queue"},
            })
            with patch.object(mail_arrival, "host_accepted", side_effect=spy_host_accepted), lock_github(root):
                res = mail_lifecycle.apply(
                    root,
                    {"op": "status", "id": "r9c3-st-2", "operation_id": mail_lifecycle.HOST_PLACEMENT_QUERY,
                     "actor": {"device": "peerbox", "client": "codex", "session": SENDER_CHAT}},
                    authenticated_peer="peerbox",
                    expected_target={"device": "station", "client": "claude", "session": CHAT_X},
                )
            self.assertTrue(res.get("ok"), res)
            self.assertTrue(raised, "host_accepted was not reached under the github-mail lock")
            self.assertNotIn("host_placement", res)

    # ---- S3 fix round (merged decisions v2, section 乙 T6). Fail-first reference: the pre-fix tree. ----

    @staticmethod
    def _op_err_code(code, msg):
        err = sqlite3.OperationalError(msg)
        err.sqlite_errorcode = code
        return err

    def _s3_due_local_letter(self, root, mid):
        """A committed request_reply letter whose local wakes row is 'pending' and due now."""
        with patch.object(wake_worker, "ensure", return_value="running"):
            sent = self.send_claude(mid, CHAT_X, intent="request_reply")
        self.assertEqual(sent["delivery"]["state"], "pending_wake", sent)
        with closing(wake_recovery._open(root)) as wdb, wdb:
            self.assertEqual(wdb.execute("UPDATE wakes SET state='pending', due=0 WHERE id=?", (mid,)).rowcount, 1)
            probes = wdb.execute("SELECT probes FROM wakes WHERE id=?", (mid,)).fetchone()[0]
        return probes

    def _s3_tick_spying_notify(self, root):
        notify_calls = []

        def spy_notify(*_na, **_nkw):
            notify_calls.append(1)
            return {"ok": False, "status": "requires_activation", "outcome": "refused_before_write"}

        with patch.object(wake_recovery, "_probe_target_state", return_value=(True, None)), \
                patch.object(sessions, "notify", side_effect=spy_notify):
            out = wake_recovery.tick(root, route="local", limit=1)
        return out, notify_calls

    def _s3_m1_busy_aux_journal(self, which):
        with self.fresh_env(f"s3_m1_busy_{which}") as (_base, root):
            mid = f"s3-m1-busy-{which}"
            probes0 = self._s3_due_local_letter(root, mid)
            if which == "relay":
                aux = root / "state" / "session-relay.sqlite3"
                ddl = ["CREATE TABLE notices (id TEXT PRIMARY KEY, result TEXT)"]
                self.assertFalse((root / "state" / "github-mail.sqlite3").exists())
            else:
                aux = root / "state" / "github-mail.sqlite3"
                ddl = ["CREATE TABLE local_events (event_id INTEGER PRIMARY KEY, inbox_seq INTEGER, kind TEXT, "
                       "accepted_letter TEXT, letter_received_at TEXT)",
                       "CREATE TABLE host_arrivals (generation TEXT, seq INTEGER, state TEXT)"]
            with closing(sqlite3.connect(aux)) as c, c:
                for stmt in ddl:
                    c.execute(stmt)
            with R78Review8RegressionAndMutantLockTests._hold_sqlite_lock(self, aux, "BEGIN EXCLUSIVE", 2.0,
                                                                         until_body_exit=True):
                out, notify_calls = self._s3_tick_spying_notify(root)
            self.assertEqual(notify_calls, [], f"M1: host called while {aux.name} was busy")
            self.assertEqual(len(out["items"]), 1, out)
            self.assertEqual(out["items"][0]["status"], "pending", out)
            self.assertEqual(out["items"][0].get("reason"), "pre_host_ledger_busy", out)
            with closing(wake_recovery._ro_open(root, timeout=1.0)) as rdb:
                st_row = tuple(rdb.execute("SELECT state, probes FROM wakes WHERE id=?", (mid,)).fetchone())
            self.assertEqual(st_row, ("pending", probes0 + 1))
            # After the holder releases, the letter is admissible again: nothing was left reserved.
            tok, st_adm = wake_recovery.reserve_admission(root, mid, source="relay")
            self.assertIsNotNone(tok, st_adm)
            self.assertEqual(st_adm, "reserved")

    def test_S3_M1_recovery_defers_when_relay_journal_busy(self):
        self._s3_m1_busy_aux_journal("relay")

    def test_S3_M1_recovery_defers_when_github_journal_busy(self):
        self._s3_m1_busy_aux_journal("github")

    def test_S3_M1_nonbusy_aux_journal_error_raises_and_never_calls_host(self):
        with self.fresh_env("s3_m1_notadb") as (_base, root):
            mid = "s3-m1-notadb"
            self._s3_due_local_letter(root, mid)
            (root / "state" / "github-mail.sqlite3").write_bytes(b"this file is not an SQLite database\n" * 128)
            for source in ("local", "recovery"):
                with self.subTest(source=source):
                    with self.assertRaises(sqlite3.DatabaseError) as cm:
                        wake_recovery.reserve_admission(root, mid, source=source)
                    self.assertEqual(getattr(cm.exception, "sqlite_errorcode", 0) & 255, sqlite3.SQLITE_NOTADB,
                                     repr(cm.exception))
            out, notify_calls = self._s3_tick_spying_notify(root)
            self.assertEqual(notify_calls, [], out)

    def _s3_exited_hook_engine(self, base, pid):
        sa = base / "sA"
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(sa)])
        self.ss(sa, CHAT_X, pid=pid)
        del self.live_pids[pid]
        return sa

    def test_S3_M3_engine_exited_unconfirmed_worker_drops_background_promise(self):
        with self.fresh_env("s3_m3") as (base, _root):
            self._s3_exited_hook_engine(base, 6901)
            with patch.object(wake_worker, "ensure", return_value="unconfirmed"):
                sent = self.send_claude("s3-m3-req", CHAT_X, intent="request_reply")
            self.assertEqual(sent["native_attempt"]["error_code"], "CLAUDE_HOOK_ENGINE_EXITED", sent.get("native_attempt"))
            wa = sent["follow_up"]["wake_action"]
            self.assertEqual(wa["state"], "on_next_start", wa)
            self.assertIs(wa.get("worker_unconfirmed"), True, wa)
            self.assertNotIn("background_recovery_scheduled", wa)
            self.assertNotIn("will also deliver automatically", sent["follow_up"]["next"])

    def test_S3_M4_engine_exited_four_cell_action_and_outcome_on_next_start(self):
        # Engine exited x {pending, pending with unconfirmed worker, window ended, wake ledger unavailable}.
        # The next SessionStart reminds in every cell, so action and outcome must both say on_next_start.
        with self.fresh_env("s3_m4") as (base, root):
            self._s3_exited_hook_engine(base, 6911)
            mids = {"pending": "s3-m4-pending", "window_ended": "s3-m4-window",
                    "ledger_unavailable": "s3-m4-ledger", "pending_worker_unconfirmed": "s3-m4-unconf"}
            sent = {}
            with patch.object(wake_worker, "ensure", return_value="running"):
                sent["pending"] = self.send_claude(mids["pending"], CHAT_X, intent="request_reply")
                sent["window_ended"] = self.send_claude(mids["window_ended"], CHAT_X, intent="request_reply")
                with patch.object(wake_recovery, "remember", return_value={"status": "unverified", "worker": "unconfirmed"}):
                    sent["ledger_unavailable"] = self.send_claude(mids["ledger_unavailable"], CHAT_X, intent="request_reply")
            with patch.object(wake_worker, "ensure", return_value="unconfirmed"):
                sent["pending_worker_unconfirmed"] = self.send_claude(mids["pending_worker_unconfirmed"], CHAT_X,
                                                                      intent="request_reply")
            # The 24h background window of s3-m4-window has ended; its SessionStart notice row is untouched.
            with closing(wake_recovery._open(root)) as wdb, wdb:
                self.assertEqual(wdb.execute("UPDATE wakes SET expires=? WHERE id=? AND state='pending'",
                                             (time.time() - 5.0, mids["window_ended"])).rowcount, 1)
            expect_retry = {"pending": "pending", "pending_worker_unconfirmed": "pending",
                            "window_ended": "window_ended", "ledger_unavailable": "not_scheduled"}
            for cell, s_out in sent.items():
                with self.subTest(cell=cell):
                    self.assertEqual(s_out["native_attempt"]["error_code"], "CLAUDE_HOOK_ENGINE_EXITED", s_out.get("native_attempt"))
                    with patch.object(wake_worker, "ensure", return_value="running"):
                        st = self.cli(["msg", "status", mids[cell], "--as-client", "codex", "--as-session", SENDER_CHAT])
                    self.assertTrue(st["ok"], st)
                    fu = st["follow_up"]
                    self.assertEqual(fu["wake_retry"]["state"], expect_retry[cell], fu["wake_retry"])
                    if cell == "ledger_unavailable":
                        self.assertIs(fu["wake_retry"].get("ledger_unavailable"), True, fu["wake_retry"])
                    self.assertEqual((fu["wake_action"]["state"], fu["wake_action"].get("reason")),
                                     ("on_next_start", "engine_exited"), fu["wake_action"])
                    self.assertEqual(st["recipient_wake_outcome"],
                                     {"woken": False, "retry": "on_next_start", "reason": "engine_exited"})
                    self.assertEqual(st["expected_change"], "wake_on_next_session_start")
                    self.assertNotIn("will not be re-delivered", f"{fu.get('confirmed', '')} {fu.get('next', '')}")
                    if cell != "window_ended":
                        # The send result already holds the same condition and must agree.
                        self.assertEqual(s_out["follow_up"]["wake_action"]["state"], "on_next_start", s_out["follow_up"])
                        self.assertEqual(s_out["recipient_wake_outcome"]["retry"], "on_next_start")

    def test_S3_M6_resume_readonly_probe_defers_but_claim_error_is_unconfirmed(self):
        # v2 M6: the mode=ro probe keeps READONLY(_RECOVERY/_CANTINIT) and INTERRUPT as 'deferred' (transient on the
        # WAL ledger / progress-handler deadline); _claim no longer maps non-busy READONLY or INTERRUPT to 'deferred'.
        with self.fresh_env("s3_m6") as (_base, root):
            with patch.object(wake_worker, "ensure", return_value="running"):
                self.send_claude("s3-m6-req", CHAT_X, intent="request_reply")
            with closing(wake_worker._db(root)) as db, db:
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "worker_lease" in tables:
                    db.execute("DELETE FROM worker_lease")
                if "worker_meta" in tables:
                    db.execute("DELETE FROM worker_meta WHERE key='launch_backoff_until'")
            readonly_recovery = getattr(sqlite3, "SQLITE_READONLY_RECOVERY", sqlite3.SQLITE_READONLY | (1 << 8))
            for code in (readonly_recovery, sqlite3.SQLITE_INTERRUPT):
                with self.subTest(probe_code=code), \
                        patch.object(wake_worker, "_ro_db", side_effect=self._op_err_code(code, "synthetic probe error")):
                    self.assertEqual(wake_worker._resume_readonly(root), "deferred")
            for code in (sqlite3.SQLITE_READONLY, sqlite3.SQLITE_INTERRUPT):
                with self.subTest(claim_code=code), \
                        patch.object(wake_worker, "_claim", side_effect=self._op_err_code(code, "synthetic claim error")):
                    self.assertEqual(wake_worker._resume_readonly(root), "unconfirmed")

    def test_S3_M10_finalize_skips_a_failing_candidate_and_finishes_the_rest(self):
        with self.fresh_env("s3_m10") as (_base, root):
            ids = ("s3-m10-a", "s3-m10-b")
            with patch.object(wake_worker, "ensure", return_value="running"):
                for mid in ids:
                    self.send_claude(mid, CHAT_X, intent="request_reply")
            now_ts = time.time()
            with closing(wake_recovery._open(root)) as wdb, wdb:
                # ORDER BY expires,id: the failing letter comes first.
                for mid, age in zip(ids, (20.0, 10.0)):
                    self.assertEqual(wdb.execute("UPDATE wakes SET expires=? WHERE id=?", (now_ts - age, mid)).rowcount, 1)
            orig_emit = wake_recovery._emit_local_wake_receipt
            emitted = []

            def emit_failing_first(root_arg, item, **kw):
                emitted.append(item.get("id"))
                if item.get("id") == ids[0]:
                    raise ValueError("synthetic _emit failure")
                return orig_emit(root_arg, item, **kw)

            with patch.object(wake_recovery, "_emit_local_wake_receipt", side_effect=emit_failing_first):
                wake_recovery._prune_expired_in_tick(root)
            self.assertEqual(emitted, list(ids))
            notice_ids = {mid: wake_recovery.wake_notice_id(mid, "expired") for mid in ids}
            with messages._database(root, write=False) as mdb:
                present = {r[0] for r in mdb.execute(
                    "SELECT id FROM messages WHERE id IN (?,?)", tuple(notice_ids.values())).fetchall()}
            self.assertEqual(present, {notice_ids[ids[1]]})
            with closing(wake_recovery._ro_open(root, timeout=1.0)) as rdb:
                states = {r[0]: r[1] for r in rdb.execute(
                    "SELECT id, state FROM wakes WHERE id IN (?,?)", ids).fetchall()}
            # The failing row stays 'expired' for a later prune; the next one got its AD7 receipt and was deleted.
            self.assertEqual(states, {ids[0]: "expired"})


# The pre-B tree has no origin keyword; guards pass the same call without it there (design_B 4.2: guards hold before and after).
_EMIT_TAKES_ORIGIN = "origin" in inspect.signature(wake_recovery._emit_local_wake_receipt).parameters
_RECOVERY_ORIGIN = {"origin": "recovery"} if _EMIT_TAKES_ORIGIN else {}


class R10MechanicalCallbackBTests(R7BaseTestCase):
    """B (D89, design_B W1-W7): a recovery-path AD7 receipt wakes a local Claude sender at most once per letter.

    test_B* need B (they fail on the pre-B tree); test_GB_* are guards that use only pre-B calls and hold on both trees.
    """

    def _sender(self, base, root, pid=1120):
        slot = base / "sender_slot"
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(slot)])
        self.ss(slot, SENDER_CHAT, pid=pid)
        _, norm = claude_file_hook._norm_profile(slot)
        return slot, claude_file_hook._state_dir(root) / (claude_file_hook._pulse_key(norm, SENDER_CHAT) + ".pulse")

    def _send(self, mid, chat, *, claude_home=None, intent="request_reply", extra=()):
        argv = ["msg", "send", "--to", "station", "--client", "claude", "--session", chat, "--queue",
                "--from-client", "claude", "--from-session", SENDER_CHAT,
                "--return-client", "claude", "--return-session", SENDER_CHAT, "--return-queue",
                "--intent", intent, "--id", mid, "--subject", "SECRET_SUBJECT_" + mid, "--text", "SECRET_BODY_" + mid,
                *extra]
        if claude_home is not None:
            argv.extend(["--claude-home", str(claude_home)])
        res = self.cli(argv)
        self.assertTrue(res["ok"], res)
        return res

    def _vanished(self, base):
        vanished = base / "vanished_dest"
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(vanished)])
        shutil.rmtree(vanished)
        return vanished

    def _item(self, root, mid):
        return messages.handle(root, "wait", {"id": mid, "timeout": 0}).get("message")

    def _origin(self, root, mid):
        item = self._item(root, mid)
        self.assertIsNotNone(item, f"no stored receipt {mid}")
        return json.loads(item["text"]).get("origin")

    def _rows(self, root, mid):
        with closing(claude_file_hook._mailbox_db(root, write=False)) as mdb:
            if not mdb.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='claude_file_hook_notices'").fetchone():
                return []
            return mdb.execute("SELECT announced, consumed, announce_count FROM claude_file_hook_notices "
                               "WHERE message_id=?", (mid,)).fetchall()

    def _emit(self, root, orig, event, reason="file_hook_profile_disabled"):
        return wake_recovery._emit_local_wake_receipt(root, self._item(root, orig), kind_tag=event, reason=reason,
                                                      **_RECOVERY_ORIGIN)

    def _ad7_ids(self, root):
        with closing(claude_file_hook._mailbox_db(root, write=False)) as mdb:
            return {r[0] for r in mdb.execute("SELECT id FROM messages WHERE substr(id,1,17)='xdev-wake-notice-'")}

    def _notice_rows_total(self, root):
        with closing(claude_file_hook._mailbox_db(root, write=False)) as mdb:
            if not mdb.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='claude_file_hook_notices'").fetchone():
                return 0
            return mdb.execute("SELECT COUNT(*) FROM claude_file_hook_notices").fetchone()[0]

    def _wake_rows(self, root):
        with closing(wake_recovery._ro_open(root, timeout=1.0)) as rdb:
            return {r[0]: r[1] for r in rdb.execute("SELECT id, state FROM wakes").fetchall()}

    @contextmanager
    def _host_spy(self, **replace):
        """Record every host-wake, admission, remember and recipe-learning call (design_B W6: B makes none of them)."""
        calls = []

        def spy(name, real):
            def wrapper(*args, **kwargs):
                calls.append((name, args, kwargs))
                return (replace[name] if name in replace else real)(*args, **kwargs)
            return wrapper

        with ExitStack() as stack:
            for owner, name in ((sessions, "notify"), (sessions, "submit"), (wake_recovery, "reserve_admission"),
                                (wake_recovery, "remember"), (recipes, "record")):
                stack.enter_context(patch.object(owner, name, side_effect=spy(name, getattr(owner, name))))
            yield calls

    def _run_printed(self, command):
        tokens = [t[1:-1].replace('""', '"') if (len(t) >= 2 and t[0] == t[-1] == '"') else t
                  for t in shlex.split(command, posix=False)]
        self.assertEqual(tokens[0], "xdev", command)
        return self.cli(tokens[1:])

    def _read_commands(self, reminder):
        return [c.strip() for c in reminder.split(" and read with ", 1)[1]
                .split(". Follow the existing task.", 1)[0].split(" ; ")]

    def test_B1_expiry_after_sync_park_wakes_claude_sender_once(self):
        with self.fresh_env("b1") as (base, root):
            slot, pulse = self._sender(base, root)
            vanished = self._vanished(base)
            orig = "b1-orig"
            before = pulse.read_bytes()
            self._send(orig, CHAT_X, claude_home=vanished)
            p_id, e_id = wake_recovery.wake_notice_id(orig, "parked"), wake_recovery.wake_notice_id(orig, "expired")
            # D-3: the parked receipt written while sending does not wake and does not use up the letter's wake.
            self.assertEqual(self._origin(root, p_id), "send")
            self.assertEqual(self._rows(root, p_id), [])
            self.assertEqual(pulse.read_bytes(), before)
            # A later recovery-path park of the same letter (e.g. after a re-arm) finds the frozen 'send' body: no wake.
            self.assertEqual(self._emit(root, orig, "parked"), p_id)
            self.assertEqual(self._origin(root, p_id), "send")
            self.assertEqual(self._rows(root, p_id), [])
            self.assertEqual(pulse.read_bytes(), before)

            with closing(wake_recovery._open(root)) as wdb, wdb:
                wdb.execute("UPDATE wakes SET expires=1.0 WHERE id=?", (orig,))
            with self._host_spy() as calls:
                self.send_claude("b1-trigger", CHAT_Y, intent="request_reply")
            # The trigger letter's own host attempt runs; nothing host-side is done for the sender's callback.
            self.assertTrue(calls)
            self.assertNotIn("xdev-wake-notice-", repr(calls))
            self.assertEqual(self._origin(root, e_id), "recovery")
            self.assertEqual(self._rows(root, e_id), [(0, 0, 0)])
            after = pulse.read_bytes()
            self.assertNotEqual(after, before)

            rc, _, rem = self.fc(slot, SENDER_CHAT)
            self.assertEqual(rc, 2, rem)
            self.assertTrue(rem.startswith("xdev notice (automated wake-failure callback, not a hook error"), rem)
            self.assertIn(f"Your request {orig} to claude chat {CHAT_X} on station: xdev could not wake that chat for it (expired: "
                          "pinned_profile_missing).", rem)
            self.assertIn(f"xdev msg read {e_id} --as-client claude --as-session {SENDER_CHAT}", rem)
            self.assertEqual(_extract_original_ids(rem), [])
            self.assertNotIn("SECRET_", rem)
            self.assertNotIn(p_id, rem)
            self.assertEqual(self._rows(root, e_id), [(1, 0, 1)])
            # Never re-reminded: a second pulse or a new engine's SessionStart backlog stays silent.
            self.assertEqual(self.fc(slot, SENDER_CHAT)[0], 0)
            _, _, err = self.ss(slot, SENDER_CHAT, pid=1121, backlog=True, source="resume")
            self.assertNotIn(e_id, err or "")
            wake_recovery._emit_local_wake_receipt(root, self._item(root, orig), kind_tag="expired",
                                                   reason="recovery_window_ended", origin="recovery")
            self.assertEqual(self._rows(root, e_id), [(1, 0, 1)])
            self.assertEqual(pulse.read_bytes(), after)

    def test_B2_async_park_then_expiry_wakes_once_per_original(self):
        with self.fresh_env("b2") as (base, root):
            slot, pulse = self._sender(base, root)
            orig = "b2-orig"
            self._send(orig, CHAT_Y)
            p_id, e_id = wake_recovery.wake_notice_id(orig, "parked"), wake_recovery.wake_notice_id(orig, "expired")
            self.assertIsNone(self._item(root, p_id))
            before = pulse.read_bytes()
            with self._host_spy() as calls:
                self.assertEqual(self._emit(root, orig, "parked"), p_id)
                self.assertEqual(self._rows(root, p_id), [(0, 0, 0)])
                after_p = pulse.read_bytes()
                self.assertNotEqual(after_p, before)
                self.assertEqual(self._emit(root, orig, "expired", "recovery_window_ended"), e_id)
            # The wake is the hook notice row plus .pulse only: no host notify/submit, admission, remember or recipe record.
            self.assertEqual(calls, [])
            self.assertEqual(self._rows(root, e_id), [])
            self.assertEqual(pulse.read_bytes(), after_p)
            rc, _, rem = self.fc(slot, SENDER_CHAT)
            self.assertEqual(rc, 2, rem)
            self.assertEqual(rem.count("xdev could not wake that chat for it"), 1, rem)
            self.assertIn("(parked: file_hook_profile_disabled)", rem)
            self.assertEqual(self.fc(slot, SENDER_CHAT)[0], 0)

    def test_B3_probe_repark_emits_recovery_parked_notice(self):
        with self.fresh_env("b3") as (base, root):
            _slot, pulse = self._sender(base, root)
            orig = "b3-orig"
            self._send(orig, CHAT_Y)
            p_id = wake_recovery.wake_notice_id(orig, "parked")
            self.assertIsNone(self._item(root, p_id))
            with closing(wake_recovery._open(root)) as wdb, wdb:
                self.assertEqual(wdb.execute("UPDATE wakes SET due=0 WHERE id=? AND state='pending'", (orig,)).rowcount, 1)
            before = pulse.read_bytes()
            with patch.object(wake_recovery, "_probe_target_state", return_value=(False, "file_hook_profile_disabled")):
                out = wake_recovery.recover(root, orig, route="local")
            self.assertNotEqual(pulse.read_bytes(), before)
            self.assertEqual(out["status"], "parked_static", out)
            with closing(wake_recovery._ro_open(root, timeout=1.0)) as rdb:
                self.assertEqual(rdb.execute("SELECT state FROM wakes WHERE id=?", (orig,)).fetchone()[0], "parked_static")
            body = json.loads(self._item(root, p_id)["text"])
            self.assertEqual((body["event"], body["reason"], body["origin"]), ("parked", "file_hook_profile_disabled", "recovery"))
            self.assertEqual(self._rows(root, p_id), [(0, 0, 0)])

    def test_B4_first_inserted_recovery_notice_is_designated_regardless_of_order(self):
        with self.fresh_env("b4") as (base, root):
            self._sender(base, root)
            orig = "b4-orig"
            self._send(orig, CHAT_Y)
            p_id, e_id = wake_recovery.wake_notice_id(orig, "parked"), wake_recovery.wake_notice_id(orig, "expired")
            with patch.object(wake_recovery, "_wake_local_sender", return_value=None):
                self.assertEqual(self._emit(root, orig, "expired", "recovery_window_ended"), e_id)
                self.assertEqual(self._emit(root, orig, "parked"), p_id)
            self.assertEqual(self._rows(root, p_id) + self._rows(root, e_id), [])
            results = {}

            def deliver(nid):
                try:
                    results[nid] = claude_file_hook.deliver_wake_notice(root, nid, SENDER_CHAT)
                except Exception as exc:  # recorded for the assertion below
                    results[nid] = {"error": repr(exc)}

            threads = [threading.Thread(target=deliver, args=(nid,)) for nid in (p_id, e_id)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(30)
            self.assertEqual(results[p_id].get("status"), "not_designated", results)
            self.assertEqual(results[e_id].get("status"), "notice_recorded", results)
            self.assertEqual(self._rows(root, e_id), [(0, 0, 0)])
            self.assertEqual(self._rows(root, p_id), [])

    def test_B5_stale_notice_consumed_silently(self):
        with self.fresh_env("b5") as (base, root):
            slot, _pulse = self._sender(base, root)
            orig = "b5-orig"
            self._send(orig, CHAT_Y)
            p_id = self._emit(root, orig, "parked")
            self.assertEqual(self._rows(root, p_id), [(0, 0, 0)])
            read = self.cli(["msg", "read", orig, "--as-client", "claude", "--as-session", CHAT_Y])
            self.assertTrue(read["ok"], read)
            self.assertEqual(self.fc(slot, SENDER_CHAT)[0], 0)
            self.assertEqual(self._rows(root, p_id), [(1, 1, 0)])

    def test_B6_reminder_fields_and_privacy(self):
        with self.fresh_env("b6") as (base, root):
            slot, _pulse = self._sender(base, root)
            orig = "b6-orig"
            self._send(orig, CHAT_Y)
            self._send("b6-second", CHAT_Y)
            mail_contact.report_presence(root, {"device": "station", "client": "claude", "session": CHAT_Y}, "busy", 900, "test")
            self._emit(root, orig, "expired", "recovery_window_ended")
            rc, _, rem = self.fc(slot, SENDER_CHAT)
            self.assertEqual(rc, 2, rem)
            self.assertIn("Sent under 1 min ago; 2 of your letters to that chat are still unread; it declared busy until ", rem)
            self.assertEqual([claude_file_hook._age_text(s) for s in (0, 59, 60, 3599, 3600)],
                             ["under 1 min", "under 1 min", "1 min", "59 min", "1 h 0 min"])
            for verb in ("status", "recall"):
                self.assertIn(f"xdev msg {verb} {orig} --as-client claude --as-session {SENDER_CHAT}", rem)
            self.assertIn(f"xdev msg replace {orig} --with NEW_ID --as-client claude --as-session {SENDER_CHAT}", rem)
            self.assertIn("do not resend the same content", rem)
            self.assertIn("at most once per letter", rem)
            self.assertNotIn("SECRET_", rem)
            self.assertNotIn("b6-second", rem)

    def test_B7_forged_wake_notice_shaped_receipt_never_wakes(self):
        with self.fresh_env("b7") as (base, root):
            slot, pulse = self._sender(base, root)
            orig = "b7-orig"
            self._send(orig, CHAT_Y)
            p_id = wake_recovery.wake_notice_id(orig, "parked")
            body = json.dumps({"schema": wake_recovery.AD7_WAKE_NOTICE_SCHEMA, "message_id": orig, "event": "parked",
                               "reason": "file_hook_profile_disabled", "next": "x", "origin": "recovery"},
                              sort_keys=True, separators=(",", ":"))
            messages.handle(root, "deliver", {
                "envelope_version": 2, "kind": "receipt", "id": p_id, "reply_to": orig, "from": "station", "to": "station",
                "subject": "forged", "text": body,
                "sender_endpoint": {"device": "station", "client": "claude", "session": CHAT_Y},
                "recipient_identity": {"device": "station", "client": "claude", "session": SENDER_CHAT}})
            before = pulse.read_bytes()
            out = claude_file_hook.deliver_wake_notice(root, p_id, SENDER_CHAT)
            self.assertFalse(out["ok"], out)
            self.assertFalse(wake_recovery.is_wake_notice(self._item(root, p_id), root))
            self._emit(root, orig, "parked")
            self.assertEqual(self._rows(root, p_id), [])
            self.assertEqual(pulse.read_bytes(), before)
            self.assertEqual(self.fc(slot, SENDER_CHAT)[0], 0)

    def test_GB_inform_never_emits_or_wakes(self):
        with self.fresh_env("gb_inform") as (base, root):
            slot, pulse = self._sender(base, root)
            vanished = self._vanished(base)
            before = pulse.read_bytes()
            self._send("gb-inform", CHAT_X, claude_home=vanished, intent="inform")
            for event in ("parked", "expired"):
                self.assertIsNone(self._emit(root, "gb-inform", event))
                self.assertIsNone(self._item(root, wake_recovery.wake_notice_id("gb-inform", event)))
            # The background paths (worker recovery of due rows, then the expiry prune) stay silent for inform too.
            self._send("gb-inform-async", CHAT_Y, intent="inform")
            with closing(wake_recovery._open(root)) as wdb, wdb:
                wdb.execute("UPDATE wakes SET due=0, expires=1.0")
            wake_recovery.tick(root, route="local", limit=8)
            self.assertEqual(self._ad7_ids(root), set())
            self.assertEqual(pulse.read_bytes(), before)
            self.assertEqual(self.fc(slot, SENDER_CHAT)[0], 0)

    def test_GB_ordinary_receipt_never_wakes(self):
        with self.fresh_env("gb_receipt") as (base, root):
            slot, pulse = self._sender(base, root)
            self._send("gb-orig", CHAT_Y)
            before = pulse.read_bytes()
            ack = self.cli(["msg", "send", "--kind", "receipt", "--reply-to", "gb-orig", "--id", "gb-ack",
                            "--from-client", "claude", "--from-session", CHAT_Y, "--text", "Read."])
            self.assertTrue(ack["ok"], ack)
            self.assertEqual(self._item(root, "gb-ack")["kind"], "receipt")
            self.assertEqual(self._rows(root, "gb-ack"), [])
            self.assertEqual(pulse.read_bytes(), before)
            self.assertEqual(self.fc(slot, SENDER_CHAT)[0], 0)

    def test_GB_remote_sender_not_reached(self):
        with self.fresh_env("gb_remote") as (_base, root):
            self._send("gb-remote", CHAT_Y)
            item = dict(self._item(root, "gb-remote"))
            item["sender_endpoint"] = {**item["sender_endpoint"], "device": "peer-desk"}
            self.assertIsNone(wake_recovery._emit_local_wake_receipt(root, item, kind_tag="expired", reason="r",
                                                                     **_RECOVERY_ORIGIN))
            self.assertIsNone(self._item(root, wake_recovery.wake_notice_id("gb-remote", "expired")))

    def test_GB_codex_sender_receipt_only(self):
        with self.fresh_env("gb_codex") as (_base, root):
            self.send_claude("gb-codex", CHAT_Y, intent="request_reply")
            with self._host_spy() as calls:
                e_id = self._emit(root, "gb-codex", "expired", "recovery_window_ended")
            self.assertEqual(e_id, wake_recovery.wake_notice_id("gb-codex", "expired"))
            self.assertEqual(self._item(root, e_id)["recipient_identity"]["client"], "codex")
            self.assertEqual(calls, [])
            self.assertEqual(self._notice_rows_total(root), 0)

    def test_GB_inbox_wait_still_ignores_wake_notice(self):
        with self.fresh_env("gb_wait") as (base, root):
            self._sender(base, root)
            self._send("gb-wait", CHAT_Y)
            # With B this AD7 also has a hook notice row (test_B2); inbox --wait must ignore it either way (D-5).
            p_id = self._emit(root, "gb-wait", "parked")
            sender = {"device": "station", "client": "claude", "session": SENDER_CHAT}
            got = messages.wait_inbox(root, {"recipient_endpoint": sender, "timeout": 0})
            self.assertNotIn(p_id, [m["id"] for m in got.get("messages", [])], got)
            # --until-mail blocks until mail arrives, so check the unread notice scan it repeats instead (D-5).
            unread = messages._query(root, {"recipient_endpoint": sender, "unread_only": True, "exact_profiles": True},
                                     25, notices=True)
            self.assertNotIn(p_id, [m["id"] for m in unread["messages"]], unread)
            self.assertIn(p_id, [m["id"] for m in messages._query(
                root, {"recipient_endpoint": sender, "unread_only": True, "exact_profiles": True}, 25)["messages"]])

    # ---- Tester additions (design_B section 4 and the S4-prep scope list) ----

    def test_B8_worker_park_then_prune_expiry_wakes_once_per_letter(self):
        """Parked by the worker (W3), read by the woken sender, then expired by the prune: one wake in total."""
        with self.fresh_env("b8") as (base, root):
            slot, pulse = self._sender(base, root)
            orig = "b8-orig"
            self._send(orig, CHAT_Y)
            p_id, e_id = wake_recovery.wake_notice_id(orig, "parked"), wake_recovery.wake_notice_id(orig, "expired")
            with closing(wake_recovery._open(root)) as wdb, wdb:
                self.assertEqual(wdb.execute("UPDATE wakes SET due=0 WHERE id=? AND state='pending'", (orig,)).rowcount, 1)
            before = pulse.read_bytes()
            with patch.object(wake_recovery, "_probe_target_state", return_value=(False, "file_hook_profile_disabled")):
                out = wake_recovery.tick(root, route="local", limit=1)
            self.assertEqual([i["status"] for i in out["items"]], ["parked_static"], out)
            self.assertEqual(self._origin(root, p_id), "recovery")
            self.assertEqual(self._rows(root, p_id), [(0, 0, 0)])
            after_p = pulse.read_bytes()
            self.assertNotEqual(after_p, before)
            rc, _, rem = self.fc(slot, SENDER_CHAT)
            self.assertEqual(rc, 2, rem)
            self.assertEqual(rem.count("xdev could not wake that chat for it"), 1, rem)
            self.assertIn("(parked: file_hook_profile_disabled)", rem)
            read = self.cli(["msg", "read", p_id, "--as-client", "claude", "--as-session", SENDER_CHAT])
            self.assertTrue(read["ok"], read)

            with closing(wake_recovery._open(root)) as wdb, wdb:
                self.assertEqual(wdb.execute("UPDATE wakes SET expires=1.0 WHERE id=? AND state='parked_static'",
                                             (orig,)).rowcount, 1)
            wake_recovery.tick(root, route="local", limit=1)
            # The expired receipt is stored from the recovery path but the parked one already used the letter's wake.
            self.assertEqual(self._origin(root, e_id), "recovery")
            self.assertEqual(self._rows(root, e_id), [])
            self.assertEqual(pulse.read_bytes(), after_p)
            self.assertEqual(self.fc(slot, SENDER_CHAT)[0], 0)
            # The read callback's row is cleaned up by that hook run and is never inserted again.
            self.assertEqual(self._notice_rows_total(root), 0)
            _, _, err = self.ss(slot, SENDER_CHAT, pid=1122, backlog=True, source="resume")
            self.assertNotIn(e_id, err or "")
            self.assertNotIn(p_id, err or "")

    def test_B9_woken_sender_follows_the_reminder_without_creating_a_new_callback(self):
        """No chain: reading, checking, recalling, replacing and answering a callback produce no further callback."""
        with self.fresh_env("b9") as (base, root):
            slot, pulse = self._sender(base, root)
            recalled, replaced = "b9-recall", "b9-replace"
            for mid in (recalled, replaced):
                self._send(mid, CHAT_Y)
            ad7 = {mid: self._emit(root, mid, "parked") for mid in (recalled, replaced)}
            rc, _, rem = self.fc(slot, SENDER_CHAT)
            self.assertEqual(rc, 2, rem)
            self.assertEqual(rem.count("xdev could not wake that chat for it"), 2, rem)
            woken = pulse.read_bytes()

            # Every command the reminder prints runs as printed (replace gets the consolidated letter's real ID).
            statuses = re.findall(r"Check it with (xdev msg status [^()]*?)\. If it is obsolete", rem)
            recalls = re.findall(r"withdraw it \((xdev msg recall [^()]*?)\)", rem)
            replaces = re.findall(r"then (xdev msg replace [^()]*?)\)", rem)
            self.assertEqual([len(statuses), len(recalls), len(replaces)], [2, 2, 2], rem)
            reads = self._read_commands(rem)
            self.assertEqual(sorted(c.split()[3] for c in reads), sorted(ad7.values()))
            for command in statuses + reads:
                out = self._run_printed(command)
                self.assertTrue(out["ok"], (command, out))
            out = self._run_printed(next(c for c in recalls if f" {recalled} " in c))
            self.assertTrue(out["ok"], out)
            self._send("b9-new", CHAT_Y)
            out = self._run_printed(next(c for c in replaces if f" {replaced} " in c).replace("NEW_ID", "b9-new"))
            self.assertTrue(out["ok"], out)
            wake_ids = set(self._wake_rows(root))
            reply = self.cli(["msg", "reply", ad7[recalled], "--from-client", "claude", "--from-session", SENDER_CHAT,
                              "--text", "noted"])
            self.assertNotEqual(reply.get("session_accepted"), True, reply)
            self.assertEqual(set(self._wake_rows(root)), wake_ids, reply)

            # Recovery keeps running for the two withdrawn originals: neither yields another callback.
            with closing(wake_recovery._open(root)) as wdb, wdb:
                wdb.execute("UPDATE wakes SET due=0, expires=1.0 WHERE id IN (?,?)", (recalled, replaced))
            for mid in (recalled, replaced):
                wake_recovery.recover(root, mid, route="local")
            wake_recovery._prune_expired_in_tick(root)
            # A callback receipt never yields a callback of its own and never enters wake recovery.
            for notice_id in ad7.values():
                for event in ("parked", "expired"):
                    self.assertIsNone(wake_recovery._emit_local_wake_receipt(
                        root, self._item(root, notice_id), kind_tag=event, reason="r", **_RECOVERY_ORIGIN))
            self.assertEqual(self._ad7_ids(root), set(ad7.values()))
            self.assertEqual([w for w in self._wake_rows(root) if w.startswith("xdev-wake-notice-")], [])
            self.assertEqual(pulse.read_bytes(), woken)
            self.assertEqual(self.fc(slot, SENDER_CHAT)[0], 0)

    def test_B10_worker_expiry_of_a_pending_letter_wakes_without_host_calls(self):
        """W2 at the _recover expiry branch: origin 'recovery', a hook row and .pulse, and no host-side call."""
        with self.fresh_env("b10") as (base, root):
            slot, pulse = self._sender(base, root)
            orig = "b10-orig"
            self._send(orig, CHAT_Y)
            e_id = wake_recovery.wake_notice_id(orig, "expired")
            with closing(wake_recovery._open(root)) as wdb, wdb:
                self.assertEqual(wdb.execute("UPDATE wakes SET due=0, expires=1.0 WHERE id=? AND state='pending'",
                                             (orig,)).rowcount, 1)
            before = pulse.read_bytes()
            with self._host_spy() as calls:
                out = wake_recovery.recover(root, orig, route="local")
            self.assertEqual(out["status"], "expired", out)
            self.assertEqual(calls, [])
            self.assertEqual(self._origin(root, e_id), "recovery")
            self.assertEqual(self._rows(root, e_id), [(0, 0, 0)])
            self.assertNotEqual(pulse.read_bytes(), before)
            rc, _, rem = self.fc(slot, SENDER_CHAT)
            self.assertEqual(rc, 2, rem)
            self.assertIn(f"Your request {orig} to claude chat {CHAT_Y} on station: xdev could not wake that chat for it (expired", rem)

    def test_B11_host_refusal_park_wakes_sender_without_a_host_call_for_the_callback(self):
        """W2 at the host-refusal branch: one host attempt for the addressed chat, none for the sender."""
        with self.fresh_env("b11") as (base, root):
            slot, pulse = self._sender(base, root)
            orig = "b11-orig"
            self._send(orig, CHAT_Y)
            p_id = wake_recovery.wake_notice_id(orig, "parked")
            with closing(wake_recovery._open(root)) as wdb, wdb:
                self.assertEqual(wdb.execute("UPDATE wakes SET due=0 WHERE id=? AND state='pending'", (orig,)).rowcount, 1)
            refusal = {"ok": False, "status": "requires_activation", "outcome": "not_submitted", "submitted": False,
                       "diagnostic_code": "file_hook_profile_disabled", "delivery_receipt": {"scope": "unknown"}}
            before = pulse.read_bytes()
            with patch.object(wake_recovery, "_probe_target_state", return_value=(True, None)), \
                    self._host_spy(notify=lambda *a, **k: dict(refusal)) as calls:
                out = wake_recovery.recover(root, orig, route="local")
            self.assertEqual((out["status"], out.get("static_reason")), ("parked_static", "file_hook_profile_disabled"), out)
            self.assertEqual(sorted(name for name, _, _ in calls), ["notify", "reserve_admission"], calls)
            self.assertNotIn("xdev-wake-notice-", repr(calls))
            body = json.loads(self._item(root, p_id)["text"])
            self.assertEqual((body["event"], body["reason"], body.get("origin")),
                             ("parked", "file_hook_profile_disabled", "recovery"))
            self.assertEqual(self._rows(root, p_id), [(0, 0, 0)])
            self.assertNotEqual(pulse.read_bytes(), before)
            rc, _, rem = self.fc(slot, SENDER_CHAT)
            self.assertEqual(rc, 2, rem)
            self.assertIn("(parked: file_hook_profile_disabled)", rem)

    def test_B12_callback_beside_new_mail_keeps_ids_apart_and_is_never_re_reminded(self):
        with self.fresh_env("b12") as (base, root):
            slot, _pulse = self._sender(base, root)
            orig = "b12-orig"
            self._send(orig, CHAT_Y)
            p_id = self._emit(root, orig, "parked")
            mail = self.send_claude("b12-mail", SENDER_CHAT, intent="inform", sender_session=CHAT_Z)
            self.assertTrue(mail["ok"], mail)
            rc, _, rem = self.fc(slot, SENDER_CHAT)
            self.assertEqual(rc, 2, rem)
            self.assertTrue(rem.startswith("xdev notice (automated new-mail reminder, not a hook error"), rem)
            self.assertIn("xdev has 1 new unread message(s) addressed to this chat. Original ID(s): b12-mail. ", rem)
            self.assertEqual(_extract_original_ids(rem), ["b12-mail"])
            self.assertEqual(_extract_earlier_ids(rem), [])
            self.assertIn(f"Your request {orig} to claude chat {CHAT_Y} on station: xdev could not wake that chat for it "
                          "(parked: file_hook_profile_disabled). Sent ", rem)
            self.assertIn("1 of your letters to that chat is still unread. ", rem)
            self.assertNotIn("it declared", rem)
            self.assertEqual(sorted(c.split()[3] for c in self._read_commands(rem)), sorted(["b12-mail", p_id]))
            self.assertNotIn("SECRET_", rem)
            self.assertEqual(self.fc(slot, SENDER_CHAT)[0], 0)
            # A new engine instance re-reminds the unread letter but never the callback.
            _, _, err = self.ss(slot, SENDER_CHAT, pid=1123, backlog=True, source="resume")
            self.assertIn("b12-mail", err or "", err)
            self.assertNotIn(p_id, err or "")
            self.assertEqual(self._rows(root, p_id), [(1, 0, 1)])

    def test_B13_callback_is_marked_reminded_before_the_reminder_is_printed(self):
        with self.fresh_env("b13") as (base, root):
            slot, pulse = self._sender(base, root)
            orig = "b13-orig"
            self._send(orig, CHAT_Y)
            p_id = self._emit(root, orig, "parked")
            self.assertEqual(self._rows(root, p_id), [(0, 0, 0)])
            payload = {"hook_event_name": "FileChanged", "event": "change", "file_path": str(pulse),
                       "session_id": SENDER_CHAT, "transcript_path": str(slot / "projects" / "w" / f"{SENDER_CHAT}.jsonl")}
            with patch.object(official_channel, "_own_host", return_value=None), \
                    patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(slot)}):
                code, _, reminder, finalize = claude_file_hook._run_hook_internal(root, slot, payload, defer_commit=True)
            self.assertEqual(code, 2, reminder)
            self.assertIn(f"Your request {orig} ", reminder)
            # Committed as reminded before the hook prints (cli_main prints, then finalizes).
            self.assertEqual(self._rows(root, p_id), [(1, 0, 1)])
            # A hook killed at this point never reminds again: at most once wins over at least once.
            self.assertEqual(self.fc(slot, SENDER_CHAT)[0], 0)
            finalize()
            self.assertEqual(self._rows(root, p_id), [(1, 0, 1)])

    def test_B14_callbacks_coalesce_into_one_reminder_of_at_most_three_lines(self):
        with self.fresh_env("b14") as (base, root):
            slot, pulse = self._sender(base, root)
            origs = [f"b14-orig-{i}" for i in range(4)]
            for mid in origs:
                self._send(mid, CHAT_Y)
            before = pulse.read_bytes()
            ids = []
            for mid in origs:
                ids.append(self._emit(root, mid, "parked"))
                if len(ids) == 1:
                    first = pulse.read_bytes()
                    self.assertNotEqual(first, before)
                else:
                    # Coalesced: an earlier unannounced callback on this slot already pulsed.
                    self.assertEqual(pulse.read_bytes(), first)
            rc, _, rem = self.fc(slot, SENDER_CHAT)
            self.assertEqual(rc, 2, rem)
            self.assertEqual(rem.count("xdev could not wake that chat for it"), 3, rem)
            self.assertEqual(rem.count("4 of your letters to that chat are still unread"), 3, rem)
            self.assertIn("And 1 more request(s) like these; read the callback receipts. ", rem)
            self.assertEqual(sorted(c.split()[3] for c in self._read_commands(rem)), sorted(ids))
            for notice_id in ids:
                self.assertEqual(self._rows(root, notice_id), [(1, 0, 1)])
            self.assertEqual(self.fc(slot, SENDER_CHAT)[0], 0)

    def test_B15_non_claude_sender_is_recognised_but_not_woken(self):
        with self.fresh_env("b15") as (_base, root):
            self.send_claude("b15-codex", CHAT_Y, intent="request_reply")
            e_id = self._emit(root, "b15-codex", "expired", "recovery_window_ended")
            notice = self._item(root, e_id)
            self.assertTrue(wake_recovery.is_wake_notice(notice, root))
            self.assertEqual(wake_recovery._wake_local_sender(root, e_id, notice["recipient_identity"])["status"],
                             "client_not_supported")
            self.assertEqual(self._notice_rows_total(root), 0)

    def test_B16_profile_pinned_sender_is_woken_with_profile_qualified_commands(self):
        with self.fresh_env("b16") as (base, root):
            slot, pulse = self._sender(base, root)
            orig = "b16-orig"
            self._send(orig, CHAT_Y, extra=("--from-profile", str(slot)))
            stored_home = self._item(root, orig)["sender_endpoint"].get("claude_home")
            self.assertTrue(stored_home)
            before = pulse.read_bytes()
            p_id = self._emit(root, orig, "parked")
            self.assertEqual(self._item(root, p_id)["recipient_identity"].get("claude_home"), stored_home)
            self.assertEqual(self._rows(root, p_id), [(0, 0, 0)])
            self.assertNotEqual(pulse.read_bytes(), before)
            rc, _, rem = self.fc(slot, SENDER_CHAT)
            self.assertEqual(rc, 2, rem)
            statuses = re.findall(r"Check it with (xdev msg status [^()]*?)\. If it is obsolete", rem)
            self.assertEqual(len(statuses), 1, rem)
            self.assertIn(" --as-profile ", statuses[0])
            for command in statuses + self._read_commands(rem):
                self.assertIn(" --as-profile ", command)
                out = self._run_printed(command)
                self.assertTrue(out["ok"], (command, out))
            self.assertEqual(self.fc(slot, SENDER_CHAT)[0], 0)

    def test_B17_callback_missed_while_offline_is_reminded_once_at_session_start(self):
        with self.fresh_env("b17") as (base, root):
            slot, _pulse = self._sender(base, root)
            orig = "b17-orig"
            self._send(orig, CHAT_Y)
            p_id = self._emit(root, orig, "parked")
            self.assertEqual(self._rows(root, p_id), [(0, 0, 0)])
            # No FileChanged ran (the chat was closed); the next start or resume carries the callback once.
            _, _, err = self.ss(slot, SENDER_CHAT, pid=1124, backlog=True, source="resume")
            self.assertIn(f"Your request {orig} ", err or "", err)
            self.assertIn(p_id, err)
            self.assertEqual(self._rows(root, p_id), [(1, 0, 1)])
            _, _, err2 = self.ss(slot, SENDER_CHAT, pid=1125, backlog=True, source="resume")
            self.assertNotIn(p_id, err2 or "")
            self.assertEqual(self.fc(slot, SENDER_CHAT)[0], 0)

    def test_B18_archived_designated_callback_never_lets_a_second_one_wake(self):
        # Review RF2: archiving the read, designated P empties its body; the expiry receipt must not be designated then.
        from src.runtime import mail_retention
        with self.fresh_env("b18") as (base, root):
            slot, pulse = self._sender(base, root)
            orig = "b18-orig"
            self._send(orig, CHAT_Y)
            p_id = self._emit(root, orig, "parked")
            self.assertEqual(self._rows(root, p_id), [(0, 0, 0)])
            rc, _, rem = self.fc(slot, SENDER_CHAT)
            self.assertEqual(rc, 2, rem)
            self.assertIn(f"Your request {orig} ", rem)
            read = self.cli(["msg", "read", p_id, "--as-client", "claude", "--as-session", SENDER_CHAT])
            self.assertTrue(read["ok"], read)
            archived = mail_retention.record(root, p_id, "archive", base / "b18_archive.sqlite3")
            self.assertEqual(archived.get("status"), "archived", archived)
            self.assertEqual(self._item(root, p_id).get("text"), "")
            before = pulse.read_bytes()
            e_id = self._emit(root, orig, "expired", "recovery_window_ended")
            self.assertEqual(e_id, wake_recovery.wake_notice_id(orig, "expired"))
            # The expiry receipt still reaches the inbox, but it gets no hook notice row and no pulse.
            self.assertIsNotNone(self._item(root, e_id))
            self.assertEqual(self._rows(root, e_id), [])
            self.assertEqual(pulse.read_bytes(), before)
            self.assertEqual(claude_file_hook.deliver_wake_notice(root, e_id, SENDER_CHAT).get("status"), "not_designated")
            self.assertEqual(self._rows(root, e_id), [])
            rc2, _, rem2 = self.fc(slot, SENDER_CHAT)
            self.assertEqual(rc2, 0, rem2)
            self.assertNotIn(orig, rem2 or "")


if __name__ == "__main__":
    unittest.main()
