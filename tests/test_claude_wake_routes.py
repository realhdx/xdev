"""P1 wake routes for Claude chats: CwdChanged re-supply, resident wait hook, honest status and learning."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from src.adapters import (claude, claude_file_hook as hook, claude_hook_state as hs, claude_profile,
                          claude_wake_waiter as waiter, official_channel, recipe_guidance, recipes)
from src.cli import contact as cli_contact, main
from src.runtime import cli_result, jobs, mail_contact, transport, wake_worker


CHAT = "d1111111-2222-4333-8444-555555555555"
CHAT_B = "e1111111-2222-4333-8444-555555555555"
SENDER = "f1111111-2222-4333-8444-555555555555"
EXEC_2331 = r"C:\Users\someone\AppData\Roaming\Claude\claude-code\2.1.331\8ceec14ae60c\claude.exe"
LEGACY_MISS = {"ok": False, "status": "requires_activation", "diagnostic_code": "live_registration_unverified_version"}
_ORIG = re.compile(r"Original ID\(s\): ([A-Za-z0-9_, -]+)\.")


def original_ids(reminder):
    found = _ORIG.search(reminder or "")
    return [x.strip() for x in found.group(1).split(",")] if found else []


def _alive(pid, start=None):
    try:
        found = official_channel._process(int(pid))
    except (TypeError, ValueError, OSError):
        return False
    return found is not None and (start is None or str(found.get("start")) == str(start))


def _identity(pid):
    found = official_channel._process(int(pid)) if pid else None
    return (int(pid), str(found["start"]) if found else None)


class WakeRouteBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))
        self.root = self.tmp / "xdev_root"
        self.root.mkdir()
        (self.root / "config.json").write_text('{"device":"station","peers":{}}', encoding="utf-8")
        self.slot = self.tmp / "profile_alpha" / "config"
        self.live_pids = {}
        self.host = None
        real_live = claude_profile._live_host

        def fake_live_host(host):
            pid, start = host.get("engine_pid"), host.get("engine_start")
            if pid in self.live_pids and self.live_pids[pid] == start:
                return {"same_user": True, "start": start, "image": "claude.exe"}
            return real_live(host)

        self.enterContext(patch.object(claude_profile, "_live_host", side_effect=fake_live_host))
        self.enterContext(patch.object(official_channel, "_own_host", side_effect=lambda client: self.host))
        self.enterContext(patch.object(transport, "home", return_value=self.root))
        self.enterContext(patch.object(jobs, "_scheduler", side_effect=AssertionError("Direct jobs._scheduler forbidden")))
        self.enterContext(patch.object(jobs, "launch_user_worker", return_value=None))
        self.enterContext(patch.object(jobs, "remove_rehearsal_worker", return_value=None))
        self.enterContext(patch.object(wake_worker, "_spawn_detached_helper", return_value="starting"))
        self.enterContext(patch("src.runtime.wake_worker.ensure", return_value="running"))
        self.enterContext(patch.dict(os.environ, {"XDEV_CLAUDE_HOME": "", "CLAUDE_CONFIG_DIR": "",
                                                  "CLAUDE_CODE_SESSION_ID": "", "CODEX_THREAD_ID": "",
                                                  "CLAUDE_CODE_EXECPATH": ""}))
        self.procs = []
        self.extra_pids = set()
        self.addCleanup(self._reap)

    # ---------------------------------------------------------------- helpers
    def cli(self, argv):
        with cli_result.capture():
            return main.main(list(argv))

    def enable(self, *extra):
        out = self.cli(["ai", "--enable-claude-hook", "--claude-home", str(self.slot), *extra])
        self.assertTrue(out["ok"], out)
        return out

    def transcript(self, session=CHAT):
        path = self.slot / "projects" / "work" / f"{session}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.touch()
        return path

    def engine(self, pid, birth=None):
        birth = birth or f"b{pid}"
        if pid is None:
            self.host = None
            return None
        self.live_pids[pid] = birth
        self.host = {"engine_pid": pid, "engine_start": birth}
        return self.host

    def hook_call(self, payload, *, backlog=False, defer=False, wait=False, poll=None):
        env = {"CLAUDE_CONFIG_DIR": str(self.slot)}
        with patch.dict(os.environ, env):
            return hook._run_hook_internal(self.root, self.slot, payload, check_backlog=backlog, defer_commit=defer,
                                           wait_mail=wait, wait_poll=poll)

    def start(self, session=CHAT, *, pid=700, cwd=None, execpath=None, backlog=False, source="startup"):
        self.engine(pid)
        payload = {"hook_event_name": "SessionStart", "session_id": session,
                   "transcript_path": str(self.transcript(session)), "source": source}
        if cwd:
            payload["cwd"] = cwd
        with patch.dict(os.environ, {"CLAUDE_CODE_EXECPATH": execpath or ""}):
            code, out, err, _ = self.hook_call(payload, backlog=backlog)
        return code, out, err

    def file_changed(self, session=CHAT, *, defer=False):
        payload = {"hook_event_name": "FileChanged", "event": "change", "file_path": str(self.pulse(session)),
                   "session_id": session, "transcript_path": str(self.transcript(session))}
        return self.hook_call(payload, defer=defer)

    def cwd_changed(self, new_cwd, session=CHAT, *, backlog=False, defer=False):
        payload = {"hook_event_name": "CwdChanged", "session_id": session, "transcript_path": str(self.transcript(session)),
                   "old_cwd": str(self.tmp), "new_cwd": new_cwd, "cwd": new_cwd}
        return self.hook_call(payload, backlog=backlog, defer=defer)

    def pulse_key(self, session=CHAT):
        return hook._pulse_key(hook._norm_profile(self.slot)[1], session)

    def pulse(self, session=CHAT):
        return hook._state_dir(self.root) / (self.pulse_key(session) + ".pulse")

    def send(self, mid, session=CHAT, *, queue=True, sender=True):
        argv = ["msg", "send", "--to", "station", "--client", "claude", "--session", session, "--id", mid,
                "--text", f"Body {mid}"]
        if queue:
            argv.append("--queue")
        if sender:
            argv += ["--from-client", "codex", "--from-session", SENDER, "--return-client", "codex",
                     "--return-session", SENDER, "--return-queue", "--intent", "request_reply"]
        else:
            argv += ["--as-device", "--one-way"]
        with patch.object(claude, "_submit_legacy", return_value=dict(LEGACY_MISS)):
            return self.cli(argv)

    def read(self, mid, session=CHAT):
        with patch.object(official_channel, "_own_host", return_value=None):
            return self.cli(["msg", "read", mid, "--as-client", "claude", "--as-session", session])

    def status(self, mid, **extra):
        return self.cli(["msg", "status", mid, "--as-client", "codex", "--as-session", SENDER])

    def settings(self):
        return json.loads((self.slot / "settings.json").read_text(encoding="utf-8"))

    def ledger(self):
        with closing(sqlite3.connect(self.root / "state" / "messages.sqlite3")) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='claude_hook_announcements'").fetchone():
                return []
            return db.execute("SELECT message_id, route FROM claude_hook_announcements ORDER BY at, rowid").fetchall()

    # ---------------------------------------------------------------- waiter processes
    def waiter_cmd(self, event="Stop", session=CHAT, poll="0.1"):
        item = hook.hook_entries(self.root, self.slot, wait_hook=True)["Stop"]["hooks"][0]
        payload = json.dumps({"hook_event_name": event, "session_id": session,
                              "transcript_path": str(self.transcript(session)), "stop_hook_active": False})
        return [item["command"], *item["args"], "--wait-poll", poll], payload.encode("utf-8")

    def spawn_waiter(self, **kw):
        cmd, payload = self.waiter_cmd(**kw)
        env = {**os.environ, "CLAUDE_CONFIG_DIR": "", "CLAUDE_CODE_EXECPATH": ""}
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        self.procs.append(proc)
        proc.stdin.write(payload)
        proc.stdin.close()
        return proc

    def lease(self, session=CHAT):
        return hs._read_json(hs.sidecar(self.root, self.pulse_key(session), ".waiter.json"))

    def wait_for(self, predicate, timeout=20.0, step=0.05):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            value = predicate()
            if value:
                return value
            time.sleep(step)
        self.fail("condition not reached in time")

    def wait_lease_change(self, previous=None):
        def ready():
            lease = self.lease()
            return lease if lease.get("token") and lease.get("token") != previous else None
        lease = self.wait_for(ready)
        if lease["pid"] != os.getpid():  # in-process waiters write this test process's own pid
            self.extra_pids.add((lease["pid"], lease.get("start")))
        return lease

    def finish(self, proc, timeout=20):
        out, err = proc.communicate(timeout=timeout)
        return proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")

    def _reap(self):
        for proc in self.procs:
            if proc.poll() is None:
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
                try:
                    proc.communicate(timeout=10)
                except Exception:
                    pass
        for pid, start in list(self.extra_pids):
            if pid != os.getpid() and _alive(pid, start):
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True)
        leftovers = [pid for pid, start in self.extra_pids if pid != os.getpid() and _alive(pid, start)]
        self.assertEqual(leftovers, [], "orphan waiter processes remain")


class HookEntriesAndCwdResupplyTests(WakeRouteBase):
    def test_enable_disable_add_and_remove_cwd_changed_and_optional_wait_hook_without_matchers(self):
        self.slot.mkdir(parents=True)
        user_stop = {"hooks": [{"type": "command", "command": "echo", "args": ["mine"]}]}
        raw_before = json.dumps({"hooks": {"Stop": [user_stop], "CwdChanged": []}}, indent=2).encode("utf-8")
        (self.slot / "settings.json").write_bytes(raw_before)

        out = self.enable()
        self.assertEqual(out["wait_hook"], "disabled")
        self.assertEqual(out["hook_events"], ["CwdChanged", "FileChanged", "SessionStart"])
        cfg = self.settings()
        self.assertEqual(cfg["hooks"]["Stop"], [user_stop])  # user's own Stop untouched, no waiter by default
        cwd_items = [h for g in cfg["hooks"]["CwdChanged"] for h in g["hooks"] if hook._is_our_hook_item(h)]
        self.assertEqual(len(cwd_items), 2)
        sync_items = [h for h in cwd_items if "--check-backlog" not in h["args"]]
        self.assertEqual(len(sync_items), 1)
        self.assertNotIn("asyncRewake", sync_items[0])
        self.assertEqual(sync_items[0]["timeout"], 5)
        self.assertTrue(any(h.get("asyncRewake") and "--check-backlog" in h["args"] for h in cwd_items))
        self.assertNotIn("matcher", json.dumps(cfg))
        self.assertTrue(hs.cwd_hook_installed(self.slot))
        self.assertFalse(hs.wait_hook_installed(self.slot))

        on = self.enable("--claude-wait-hook", "on")
        self.assertEqual(on["wait_hook"], "enabled")
        cfg = self.settings()
        stop_ours = [h for g in cfg["hooks"]["Stop"] for h in g["hooks"] if hook._is_our_hook_item(h)]
        self.assertEqual(len(stop_ours), 1)
        self.assertEqual(stop_ours[0]["timeout"], hook.WAIT_HOOK_TIMEOUT)
        self.assertTrue(stop_ours[0]["asyncRewake"])
        self.assertIn("--wait-mail", stop_ours[0]["args"])
        self.assertIn(user_stop, cfg["hooks"]["Stop"])
        self.assertTrue(hs.wait_hook_installed(self.slot))
        self.assertNotIn("matcher", json.dumps(cfg))
        # Re-enable without the option keeps the current choice.
        self.assertEqual(self.enable()["wait_hook"], "enabled")
        off = self.enable("--claude-wait-hook", "off")
        self.assertEqual(off["wait_hook"], "disabled")
        self.assertEqual(self.settings()["hooks"]["Stop"], [user_stop])

        self.enable("--claude-wait-hook", "on")
        disabled = self.cli(["ai", "--disable-claude-hook", "--claude-home", str(self.slot)])
        self.assertEqual(disabled["status"], "profile_hook_disabled")
        self.assertEqual((self.slot / "settings.json").read_bytes(), raw_before)
        bad = self.cli(["ai", "--disable-claude-hook", "--claude-home", str(self.slot), "--claude-wait-hook", "on"])
        self.assertFalse(bad["ok"])

    def test_sync_cwd_changed_resupplies_registered_pulse_without_db_writes_and_is_silent_otherwise(self):
        self.enable()
        self.start(pid=701, cwd=str(self.tmp))
        pdb = hook._state_dir(self.root) / "profiles.sqlite3"
        before = (pdb.read_bytes(), pdb.stat().st_mtime_ns)
        code, out, err, _ = self.cwd_changed(str(self.tmp / "sub"))
        self.assertEqual((code, err), (0, None))
        self.assertEqual(out, {"hookSpecificOutput": {"hookEventName": "CwdChanged", "watchPaths": [str(self.pulse())]}})
        self.assertEqual((pdb.read_bytes(), pdb.stat().st_mtime_ns), before)
        self.assertFalse(pdb.with_name(pdb.name + "-journal").exists())
        supply = hs.read_supply(self.root, self.pulse_key())
        self.assertEqual(supply["event"], "CwdChanged")
        self.assertEqual(supply["cwd"], hs.cwd_key(str(self.tmp / "sub")))

        # Store busy (exclusive lock): still answers from the existing private pulse.
        holder = sqlite3.connect(pdb, timeout=5, isolation_level=None)
        try:
            holder.execute("BEGIN EXCLUSIVE")
            t0 = time.monotonic()
            code, out, _, _ = self.cwd_changed(str(self.tmp / "sub2"))
            self.assertLess(time.monotonic() - t0, 2.0)
            self.assertEqual(out["hookSpecificOutput"]["watchPaths"], [str(self.pulse())])
        finally:
            holder.execute("ROLLBACK")
            holder.close()

        # Unregistered chat: no pulse -> silent; a stray pulse without registration -> silent.
        self.assertEqual(self.cwd_changed(str(self.tmp), session=CHAT_B)[:3], (0, None, None))
        self.pulse(CHAT_B).write_bytes(b"")
        self.assertEqual(self.cwd_changed(str(self.tmp), session=CHAT_B)[:3], (0, None, None))
        # Registered chat whose pulse vanished -> silent.
        moved = self.pulse().with_suffix(".bak")
        self.pulse().rename(moved)
        self.assertEqual(self.cwd_changed(str(self.tmp))[:3], (0, None, None))
        moved.rename(self.pulse())
        # Transcript outside this profile, subagent payloads, broken payloads -> silent.
        outside = self.tmp / "elsewhere" / f"{CHAT}.jsonl"
        bad = {"hook_event_name": "CwdChanged", "session_id": CHAT, "transcript_path": str(outside), "new_cwd": "x"}
        self.assertEqual(self.hook_call(bad)[:3], (0, None, None))
        sub = {"hook_event_name": "CwdChanged", "session_id": CHAT, "agent_id": "a1",
               "transcript_path": str(self.transcript()), "new_cwd": "x"}
        self.assertEqual(self.hook_call(sub)[:3], (0, None, None))
        # Disabled profile -> silent.
        self.cli(["ai", "--disable-claude-hook", "--claude-home", str(self.slot)])
        self.assertEqual(self.cwd_changed(str(self.tmp))[:3], (0, None, None))

    def test_cwd_changed_command_runs_through_installed_entry_and_never_fails_loudly(self):
        self.enable()
        self.start(pid=None)
        item = next(h for g in self.settings()["hooks"]["CwdChanged"] for h in g["hooks"]
                    if hook._is_our_hook_item(h) and "--check-backlog" not in h["args"])
        payload = json.dumps({"hook_event_name": "CwdChanged", "session_id": CHAT, "transcript_path": str(self.transcript()),
                              "old_cwd": "C:\\a", "new_cwd": "C:\\b", "cwd": "C:\\b"}).encode("utf-8")
        env = {**os.environ, "CLAUDE_CONFIG_DIR": ""}
        res = subprocess.run([item["command"], *item["args"]], input=payload, capture_output=True, timeout=30, env=env)
        self.assertEqual((res.returncode, res.stderr), (0, b""))
        self.assertEqual(json.loads(res.stdout)["hookSpecificOutput"]["watchPaths"], [str(self.pulse())])
        for junk in (b"[]", b"{not json", b'{"hook_event_name":"CwdChanged","session_id":"x"}'):
            res = subprocess.run([item["command"], *item["args"]], input=junk, capture_output=True, timeout=30, env=env)
            self.assertEqual((res.returncode, res.stdout, res.stderr), (0, b"", b""))

    def test_cwd_backlog_reminds_only_unannounced_rows_and_never_re_reminds(self):
        self.enable()
        self.start(pid=702)
        self.send("cwd-a", sender=False)
        code, _, reminder, _ = self.cwd_changed(str(self.tmp / "x"), backlog=True)
        self.assertEqual(code, 2)
        self.assertEqual(original_ids(reminder), ["cwd-a"])
        self.assertEqual(self.cwd_changed(str(self.tmp / "y"), backlog=True)[0], 0)
        self.assertEqual(self.file_changed()[0], 0)
        # A new engine instance: the CwdChanged check still never re-reminds (only startup/resume may).
        self.start(pid=703)
        self.assertEqual(self.cwd_changed(str(self.tmp / "z"), backlog=True)[0], 0)
        self.send("cwd-b", sender=False)
        code, _, reminder, commit = self.cwd_changed(str(self.tmp / "w"), backlog=True, defer=True)
        self.assertEqual((code, original_ids(reminder)), (2, ["cwd-b"]))
        commit()  # already committed before returning (commit-first); the callable is a no-op
        self.assertEqual([r for r in self.ledger() if r[0].startswith("cwd-")],
                         [("cwd-a", "cwd-backlog"), ("cwd-b", "cwd-backlog")])


class DiagnosticsVersionAndListenerTests(WakeRouteBase):
    def test_one_bounded_diagnostic_line_per_call_and_last_event_seen(self):
        self.enable()
        self.start(pid=704, execpath=EXEC_2331)
        self.send("diag-1", sender=False)
        code, _, _, _ = self.file_changed()
        self.assertEqual(code, 2)
        log = (hook._state_dir(self.root) / "hook-diagnostics.log").read_text(encoding="utf-8").splitlines()
        calls = [json.loads(x) for x in log if '"hook_call"' in x]
        self.assertEqual([c["detail"].split()[0] for c in calls], ["ev=SessionStart", "ev=FileChanged"])
        last = calls[-1]["detail"]
        self.assertIn("mode=async m=1 rc=2 pk=" + self.pulse_key()[:16], last)
        for line in log:
            self.assertNotIn(str(self.root), line)
            self.assertNotIn(str(self.slot), line)
            self.assertNotIn("Body", line)
        seen = hs.read_seen(self.root, self.pulse_key())
        self.assertEqual(seen["last_event"], "FileChanged")
        self.assertIn("file_changed_at", seen)
        self.assertEqual(hs.read_supply(self.root, self.pulse_key())["engine_version"], "2.1.331")

    def test_engine_version_capture_is_reported_by_check_and_sender_feedback(self):
        self.assertEqual(hs.engine_version({"CLAUDE_CODE_EXECPATH": EXEC_2331}), "2.1.331")
        self.assertEqual(hs.engine_version({"CLAUDE_CODE_EXECPATH": "C:/x/claude-code/2.1.337/claude.exe"}), "2.1.337")
        self.assertIsNone(hs.engine_version({"CLAUDE_CODE_EXECPATH": r"C:\n\node_modules\@a\claude-code\bin\other.exe"}))
        self.assertIsNone(hs.engine_version({"CLAUDE_CODE_EXECPATH": r"C:\x\claude-code\99999.1.1\claude.exe"}))
        self.assertIsNone(hs.engine_version({}))
        self.enable()
        self.start(pid=705, execpath=EXEC_2331)
        sent = self.send("ver-1")
        self.assertEqual(sent["native_attempt"]["host_version"], "2.1.331")
        checked = self.cli(["ai", "--check", "--client", "claude", "--session", CHAT])
        self.assertEqual(checked["receiver_check"]["observations"]["host_version"], "2.1.331")

    def test_listener_state_classification(self):
        self.enable()
        self.start(pid=706, cwd=str(self.tmp / "proj"))
        sent = self.send("ls-1", sender=False)
        self.assertEqual(sent["native_attempt"]["listener_state"], "watch_expected")
        self.assertEqual(sent["recipient_wake_outcome"]["listener_state"], "watch_expected")
        slot = hook.lookup_slot(self.root, CHAT)
        # The chat cd'ed (newer transcript entry, different cwd) and no CwdChanged re-supply arrived.
        supply_at = hs.read_supply(self.root, self.pulse_key())["at"]
        later = datetime.fromtimestamp(supply_at + 1.5, timezone.utc).isoformat().replace("+00:00", "Z")
        with self.transcript().open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "user", "cwd": str(self.tmp / "elsewhere"), "timestamp": later}) + "\n")
        view = hs.listener_view(self.root, slot)
        self.assertEqual(view["listener_state"], "watch_lost_after_cd")
        self.assertIn("restarting or resuming", hs.signal_next_action(view))
        lost = self.send("ls-2", sender=False)
        self.assertEqual(lost["native_attempt"]["listener_state"], "watch_lost_after_cd")
        self.assertEqual(lost["recipient_wake_outcome"]["reason"], "hook_signal_written")
        self.assertEqual(lost["follow_up"]["wake_action"]["reason"], "watch_lost_after_cd")
        # The CwdChanged hook re-supplies the same pulse for the new cwd.
        while time.time() < supply_at + 0.7:
            time.sleep(0.05)
        self.cwd_changed(str(self.tmp / "elsewhere"))
        self.assertEqual(hs.listener_view(self.root, slot)["listener_state"], "watch_expected")
        # Without the CwdChanged hook installed, nothing is promised.
        cfg = self.settings()
        cfg["hooks"].pop("CwdChanged")
        (self.slot / "settings.json").write_text(json.dumps(cfg), encoding="utf-8")
        self.assertEqual(hs.listener_view(self.root, slot)["listener_state"], "watch_unconfirmed")
        # Unattested engine.
        self.assertEqual(hs.listener_view(self.root, {**slot, "engine_state": "unattested"})["listener_state"],
                         "listener_unverified")
        # No supply record at all.
        hs.remove_sidecars(self.root, self.pulse_key())
        self.enable()
        self.assertEqual(hs.listener_view(self.root, slot)["listener_state"], "watch_unconfirmed")


class AtMostOnceAndLearningTests(WakeRouteBase):
    def test_concurrent_routes_remind_each_letter_at_most_once(self):
        self.enable()
        self.start(pid=707)
        for rnd in range(3):
            ids = [f"amo{rnd}x{i}" for i in range(4)]
            for mid in ids:
                self.send(mid, sender=False)
            barrier = threading.Barrier(8)
            reminders, errors = [], []

            def route(kind):
                try:
                    barrier.wait(timeout=10)
                    if kind == "fc":
                        code, _, text, fin = self.file_changed(defer=True)
                        if code == 2:
                            reminders.append(text)
                            fin()
                    elif kind == "wait":
                        _, norm = hook._norm_profile(self.slot)
                        scope = hook.lookup_slot(self.root, CHAT)["scope"]
                        text, _ = waiter._collect_committed(self.root, CHAT, norm, scope, self.pulse_key())
                        if text:
                            reminders.append(text)
                    elif kind == "cwd":
                        code, _, text, _ = self.cwd_changed(str(self.tmp), backlog=True, defer=True)
                        if code == 2:
                            reminders.append(text)
                    else:
                        code, _, text, fin = self.hook_call(
                            {"hook_event_name": "SessionStart", "session_id": CHAT, "source": "startup",
                             "transcript_path": str(self.transcript())}, backlog=True, defer=True)
                        if code == 2:
                            reminders.append(text)
                            fin()
                except Exception as exc:  # pragma: no cover - surfaced below
                    errors.append(repr(exc))

            threads = [threading.Thread(target=route, args=(k,)) for k in ("fc", "wait", "cwd", "start") * 2]
            for t in threads:
                t.start()
            for t in threads:
                t.join(30)
            self.assertEqual(errors, [])
            listed = [mid for text in reminders for mid in original_ids(text)]
            self.assertEqual(sorted(listed), sorted(ids), reminders)
        routes = {route for _, route in self.ledger()}
        self.assertTrue(routes <= set(hs.ROUTES))

    def test_realtime_announcements_are_file_hook_evidence_and_startup_backlog_is_not(self):
        scope = self.enable()["scope"]

        def state():
            return recipes.decide(self.root, "claude", CHAT, scope=scope, baseline=claude.BASELINE_RECIPE,
                                  observed=claude.FILE_HOOK_RECIPE)["state"]

        self.start(pid=708)
        self.send("learn-0", sender=False)
        self.start(pid=708, backlog=True)  # startup backlog announces learn-0: no evidence
        self.assertEqual(state(), "unmatched")
        self.send("learn-1", sender=False)
        self.assertEqual(self.file_changed()[0], 2)
        self.assertEqual(state(), "candidate")
        self.send("learn-2", sender=False)
        self.assertEqual(self.file_changed()[0], 2)
        self.assertFalse(hs.hook_route(self.root, CHAT)["verified"])
        self.start(pid=709)  # a second engine instance makes the streak diverse
        self.send("learn-3", sender=False)
        self.assertEqual(self.file_changed()[0], 2)
        self.assertEqual(state(), "canonical")
        self.assertTrue(hs.hook_route(self.root, CHAT)["verified"])
        # Verified: an immediate send no longer reports host_contract_changed drift; P4 (1): it takes the hook route.
        now_send = self.send("learn-now", queue=False, sender=False)
        notice = now_send["session_notification"]
        self.assertNotIn("recipe_feedback", notice)
        self.assertEqual(notice["error_code"], "CLAUDE_HOOK_SIGNAL_WRITTEN")
        self.assertEqual(notice["route_taken"]["route"], "file_hook")


class WakeStatusTests(WakeRouteBase):
    def test_status_names_realtime_next_start_and_read_without_wake(self):
        self.enable()
        self.start(pid=710)
        self.send("st-rt")
        self.assertEqual(self.file_changed()[0], 2)
        self.read("st-rt")
        out = self.status("st-rt")
        woke = out["recipient_wake_outcome"]  # P4 (5): woken=true carries the receiver's source and time
        self.assertEqual({k: woke[k] for k in ("woken", "retry", "reason", "wake_route", "wake_source")},
                         {"woken": True, "retry": "none", "reason": "woken_realtime", "wake_route": "file-changed",
                          "wake_source": "receiver_announcement_ledger"})
        self.assertTrue(woke["announced_at"])
        self.send("st-ns")
        self.start(pid=711, backlog=True, source="resume")
        self.read("st-ns")
        # R06: the next-start verdict also names when the startup reminder happened (subset check).
        ns = self.status("st-ns")["recipient_wake_outcome"]
        self.assertEqual({k: ns[k] for k in ("woken", "retry", "reason", "wake_route")},
                         {"woken": False, "retry": "none", "reason": "reminded_on_next_start",
                          "wake_route": "startup-backlog"})
        self.assertTrue(ns["announced_at"])
        self.send("st-rw")
        self.read("st-rw")
        self.assertEqual(self.status("st-rw")["recipient_wake_outcome"],
                         {"woken": False, "retry": "none", "reason": "read_without_wake"})

    def test_pending_signal_not_consumed_after_window_reports_recipient_not_consuming(self):
        self.enable()
        self.start(pid=712)
        self.send("st-nc")
        fresh = self.status("st-nc")
        self.assertEqual(fresh["recipient_wake_outcome"]["reason"], "hook_signal_written")
        future = (datetime.now(timezone.utc) + timedelta(seconds=200)).isoformat(timespec="milliseconds")
        with patch.object(mail_contact, "now", return_value=future):
            late = self.status("st-nc")
        outcome = late["recipient_wake_outcome"]
        self.assertEqual(outcome["reason"], "recipient_not_consuming")
        self.assertIs(outcome["woken"], False)
        self.assertEqual(outcome["retry"], "on_next_start")
        self.assertEqual(outcome["basis"], "notice_not_announced")
        self.assertIn("Restarting or resuming", late["follow_up"]["next"])
        # Once a real-time route announced it, the same check says so instead.
        self.assertEqual(self.file_changed()[0], 2)
        with patch.object(mail_contact, "now", return_value=future):
            woke = self.status("st-nc")
        self.assertEqual(woke["recipient_wake_outcome"]["reason"], "woken_realtime_unread")
        self.assertIs(woke["recipient_wake_outcome"]["woken"], True)

    def test_refine_outcome_unit_rules_and_status_without_identity(self):
        sub = {"native_attempt": {"error_code": "CLAUDE_HOOK_SIGNAL_WRITTEN", "observed_at": "2026-12-09T00:00:00+00:00"}}
        base = {"woken": True, "retry": "none", "reason": "already_read"}
        # R06 repair round 2: a read state's observation carries its read time (as every real status observation
        # does); woken=true now needs that take-up time, so the synthetic observation names one.
        obs = lambda notice: {"ok": True, "scope": "recipient_mailbox", "hook_notice": notice,
                              "received_at": "2026-12-09T00:00:00+00:00", "read_scope": "session",
                              "read_at": "2026-12-09T00:00:30+00:00"}
        self.assertEqual(hs.refine_outcome(base, "read", sub)["reason"], "read_wake_source_unverified")
        self.assertEqual(hs.refine_outcome(base, "read", sub, observation=obs({"announced": False}))["reason"],
                         "read_without_wake")
        # R06: a route with no time and no recorded cause is not a realtime wake (was woken_realtime before R06; the
        # sender's last step then made it realtime_time_unreported). With the receiver's arrival cause it is one.
        self.assertEqual(hs.refine_outcome(base, "read", sub, observation=obs(
            {"announced": True, "first_route": "wait-hook"}))["reason"], "reminded_route_unrecorded")
        self.assertEqual(hs.refine_outcome(base, "read", sub, observation=obs(
            {"announced": True, "first_route": "wait-hook", "first_announced_at": "2026-12-09T00:00:05+00:00",
             "announcements": [{"route": "wait-hook", "at": "2026-12-09T00:00:05+00:00", "cause": "arrival"}]}))
            ["reason"], "woken_realtime")
        self.assertEqual(hs.refine_outcome(base, "read", sub, observation=obs({"announced": True}))["reason"],
                         "reminded_route_unrecorded")
        self.assertEqual(hs.refine_outcome(base, "read", {"native_attempt": {"error_code": "OTHER"}}), base)
        pending = {"woken": "unconfirmed", "retry": "on_next_start", "reason": "hook_signal_written",
                   "listener_state": "watch_expected"}
        remote_late = hs.refine_outcome(pending, "pending_wake", sub, as_of="2026-12-09T00:03:00+00:00")
        self.assertEqual((remote_late["reason"], remote_late["basis"]), ("recipient_not_consuming", "unread_after_window"))
        self.assertEqual(hs.refine_outcome(pending, "pending_wake", sub, as_of="2026-12-09T00:01:00+00:00"), pending)
        unverified = {**pending, "listener_state": "listener_unverified"}
        self.assertEqual(hs.refine_outcome(unverified, "pending_wake", sub, as_of="2026-12-09T01:00:00+00:00"),
                         unverified)
        self.enable()
        self.start(pid=713)
        self.send("st-id")
        bare = self.cli(["msg", "status", "st-id"])
        self.assertEqual(bare["status"], "no_matching_report_request")
        self.assertEqual(bare["missing"], ["--as-client", "--as-session"])
        self.assertIn("--as-client", bare["next_action"])

    def test_immediate_letter_to_hook_chat_names_the_hook_route_not_activation(self):
        self.enable()
        self.start(pid=714, execpath=EXEC_2331)
        sent = self.send("now-1", queue=False, sender=False)
        notice = sent["session_notification"]
        # P4 (1): the default send itself takes the hook route; no activation and no "resend with --queue".
        self.assertEqual(notice["error_code"], "CLAUDE_HOOK_SIGNAL_WRITTEN")
        self.assertEqual(notice["route_taken"]["route"], "file_hook")
        self.assertNotIn("Activate the", str(notice.get("next_action")))
        self.assertEqual(self.file_changed()[0], 2)
        plain = recipe_guidance.feedback("claude", CHAT, "x", claude.BASELINE_RECIPE, "unverified-live-version",
                                         "host_contract_changed")
        self.assertTrue(any("no eligible alternate receiver" in line for line in plain["inspection_checklist"]))
        # ai --check on a live but unverified-version chat names the hook route as the way to reach it.
        unverified = {"state": "not_ready", "status": "binding_unverified", "reason": "live_registration_unverified_version"}
        with patch.object(main.sessions, "readiness", return_value=unverified):
            checked = self.cli(["ai", "--check", "--client", "claude", "--session", CHAT])
        check = checked["receiver_check"]
        self.assertEqual(check["alternate_route"]["route"], claude.FILE_HOOK_RECIPE)
        self.assertEqual(check["inspect"], [hs.HOOK_QUEUE_NEXT])


class ResidentWaitHookTests(WakeRouteBase):
    def setUp(self):
        super().setUp()
        self.enable("--claude-wait-hook", "on")
        self.start(pid=None)  # unattested registration: the waiter anchors on its parent process

    def test_waiter_supersede_exit_two_once_and_disable(self):
        first = self.spawn_waiter()
        lease_a = self.wait_lease_change()
        second = self.spawn_waiter()
        lease_b = self.wait_lease_change(lease_a["token"])
        code, out, err = self.finish(first)
        self.assertEqual((code, out, err), (0, "", ""))  # superseded by the newer waiter
        self.send("wait-1", sender=False)
        code, _, err = self.finish(second)
        self.assertEqual(code, 2)
        self.assertEqual(original_ids(err), ["wait-1"])
        self.assertIn(("wait-1", "wait-hook"), self.ledger())
        # Re-armed waiter (as after the next turn's Stop) never repeats wait-1; FileChanged does not either.
        third = self.spawn_waiter()
        lease_c = self.wait_lease_change(lease_b["token"])
        self.assertEqual(self.file_changed()[0], 0)
        self.send("wait-2", sender=False)
        code, _, err = self.finish(third)
        self.assertEqual((code, original_ids(err)), (2, ["wait-2"]))
        # Disabling the profile hook ends a waiting hook with exit 0.
        fourth = self.spawn_waiter()
        lease_d = self.wait_lease_change(lease_c["token"])
        self.cli(["ai", "--disable-claude-hook", "--claude-home", str(self.slot)])
        code, out, err = self.finish(fourth)
        self.assertEqual((code, out, err), (0, "", ""))
        for lease in (lease_a, lease_b, lease_c, lease_d):
            self.wait_for(lambda: not _alive(lease["pid"], lease.get("start")))
        diag = (hook._state_dir(self.root) / "hook-diagnostics.log").read_text(encoding="utf-8")
        self.assertIn("exit=superseded", diag)
        self.assertIn("exit=mail", diag)
        self.assertIn("exit=registration_gone", diag)

    def test_waiter_exits_when_registered_engine_or_parent_process_is_gone(self):
        # Attested registration: the engine (pid, birth) stops being live.
        self.start(pid=720)
        payload = {"hook_event_name": "Stop", "session_id": CHAT, "transcript_path": str(self.transcript())}
        results = []
        worker = threading.Thread(target=lambda: results.append(self.hook_call(payload, wait=True, poll=0.05)))
        worker.start()
        self.wait_lease_change()
        self.live_pids.pop(720)
        worker.join(15)
        self.assertFalse(worker.is_alive())
        self.assertEqual(results[0][:3], (0, None, None))
        # Unattested registration: the hook's parent process (the engine side) dies.
        self.start(pid=None)
        anchor = subprocess.Popen([sys.executable, "-I", "-B", "-c", "import time; time.sleep(60)"],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(anchor)
        identity = (anchor.pid, str(official_channel._process(anchor.pid)["start"]))
        results.clear()
        with patch.object(waiter, "_parent", return_value=identity):
            worker = threading.Thread(target=lambda: results.append(self.hook_call(payload, wait=True, poll=0.05)))
            worker.start()
            previous = self.lease()["token"]
            self.wait_lease_change(previous)
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(anchor.pid)], capture_output=True)
            worker.join(15)
        self.assertFalse(worker.is_alive())
        self.assertEqual(results[0][:3], (0, None, None))
        diag = (hook._state_dir(self.root) / "hook-diagnostics.log").read_text(encoding="utf-8")
        self.assertEqual(diag.count("exit=engine_gone"), 2)
        self.assertIn("mode=wait m=0 rc=0", diag)

    def test_waiter_process_leaves_no_orphan_when_its_parent_chain_is_killed(self):
        cmd, payload = self.waiter_cmd(event="SessionStart")
        script = ("import subprocess,sys,time\n"
                  "p=subprocess.Popen(sys.argv[2:],stdin=subprocess.PIPE)\n"
                  "p.stdin.write(sys.argv[1].encode());p.stdin.close()\n"
                  "time.sleep(120)\n")
        engine = subprocess.Popen([sys.executable, "-I", "-B", "-c", script, payload.decode("utf-8"), *cmd],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  env={**os.environ, "CLAUDE_CONFIG_DIR": ""})
        self.procs.append(engine)
        lease = self.wait_lease_change()
        parent = official_channel._parents().get(lease["pid"])
        self.assertTrue(parent and parent != os.getpid())
        self.extra_pids.add(_identity(parent))
        subprocess.run(["taskkill", "/F", "/PID", str(parent)], capture_output=True)
        # Either the waiter notices its parent is gone or it is ended with it; it never lingers.
        self.wait_for(lambda: not _alive(lease["pid"], lease.get("start")), timeout=15)

    def test_waiter_ignores_subagents_and_unregistered_chats(self):
        sub = {"hook_event_name": "Stop", "session_id": CHAT, "agent_id": "sub-1",
               "transcript_path": str(self.transcript())}
        t0 = time.monotonic()
        self.assertEqual(self.hook_call(sub, wait=True)[:3], (0, None, None))
        self.assertEqual(self.hook_call({**sub, "agent_id": None, "hook_event_name": "PreToolUse"}, wait=True)[:3],
                         (0, None, None))
        self.assertLess(time.monotonic() - t0, 2.0)
        with patch.object(waiter, "REGISTRATION_GRACE_SECONDS", 0.3):
            unreg = {"hook_event_name": "Stop", "session_id": CHAT_B, "transcript_path": str(self.transcript(CHAT_B))}
            self.assertEqual(self.hook_call(unreg, wait=True, poll=0.05)[:3], (0, None, None))


if __name__ == "__main__":
    unittest.main()
