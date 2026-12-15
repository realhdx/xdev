"""P2: the Claude native pipe route as a learned parallel route.

Synthetic registrations and keys in temporary folders, a real local named pipe served by this test process, temporary
transcripts and debug logs. No real Claude engine, key, token or settings file is touched.
"""
from contextlib import closing
import ctypes
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from src.adapters import (claude, claude_engine_versions as versions, claude_file_hook as hook,
                          claude_hook_state as hs, claude_inbound_policy as inbound, claude_pipe_route as route,
                          recipes)
from src.runtime import mail_contact, messages

try:
    from test_claude_wake_routes import CHAT, LEGACY_MISS, SENDER, WakeRouteBase, original_ids
except ImportError:  # pragma: no cover - loaded as tests.<name>
    from tests.test_claude_wake_routes import CHAT, LEGACY_MISS, SENDER, WakeRouteBase, original_ids


IMAGE_2331 = r"C:\fixture\Claude\claude-code\2.1.331\8ceec14ae60c\claude.exe"
WINDOWS = sys.platform == "win32"


class PipeServer:
    """One local named-pipe instance served by this process; records each connection's bytes."""

    def __init__(self):
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateNamedPipeW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                       wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
        k.CreateNamedPipeW.restype = wintypes.HANDLE
        k.ConnectNamedPipe.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
        k.ConnectNamedPipe.restype = wintypes.BOOL
        k.DisconnectNamedPipe.argtypes = [wintypes.HANDLE]
        k.ReadFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                               ctypes.c_void_p]
        k.ReadFile.restype = wintypes.BOOL
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        k.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                  wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        k.CreateFileW.restype = wintypes.HANDLE
        self.k = k
        self.invalid = ctypes.c_void_p(-1).value
        self.name = "\\\\.\\pipe\\cc-msg-" + secrets.token_hex(16)
        self.handle = k.CreateNamedPipeW(self.name, 0x1, 0x0, 1, 65536, 65536, 0, None)
        if self.handle in (None, self.invalid):
            raise OSError("fixture pipe could not be created")
        self.received = []
        self.closing = False
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        from ctypes import wintypes
        buf = ctypes.create_string_buffer(65536)
        while not self.closing:
            if not self.k.ConnectNamedPipe(self.handle, None) and ctypes.get_last_error() != 535:
                break
            data, n = bytearray(), wintypes.DWORD()
            while self.k.ReadFile(self.handle, buf, 65536, ctypes.byref(n), None) and n.value:
                data += buf.raw[:n.value]
            if self.closing:
                break
            self.received.append(bytes(data))
            self.k.DisconnectNamedPipe(self.handle)

    def wait(self, count, timeout=5.0):
        end = time.monotonic() + timeout
        while len(self.received) < count and time.monotonic() < end:
            time.sleep(0.02)
        return list(self.received)

    def close(self):
        self.closing = True
        client = self.k.CreateFileW(self.name, 0x40000000, 0, None, 3, 0, None)
        if client not in (None, self.invalid):
            self.k.CloseHandle(client)
        self.thread.join(5)
        self.k.CloseHandle(self.handle)


@unittest.skipUnless(WINDOWS, "native Windows named pipes")
class PipeRouteBase(WakeRouteBase):
    def setUp(self):
        super().setUp()
        self.managed = self.tmp / "managed"
        self.managed.mkdir()
        self.enterContext(patch.object(inbound, "MANAGED_DIRS", (str(self.managed),)))
        self.enterContext(patch.object(inbound, "_registry_settings", return_value=[]))
        self.enterContext(patch.object(route, "ADMISSION_WAIT_SECONDS", 0))
        self.enterContext(patch.object(claude, "_candidate_homes", return_value=([], False)))
        self.pid = os.getpid()
        self.start_ft = "133777000000000001"
        self.domain = "win32:" + socket.gethostname().lower()
        self.image = IMAGE_2331

        def fake_process(pid):
            if pid == self.pid:
                return {"start": self.start_ft, "image": self.image, "same_user": True, "pid_domain": self.domain}
            return None

        self.enterContext(patch.object(claude, "_process", side_effect=fake_process))
        self.writes = []

        def in_process_write(registration, notice):
            self.writes.append((registration, notice))
            route._WRITE_STARTED = False
            try:
                route._worker({"registration": registration, "notice": notice})
                return "written_unverified"
            except Exception:
                return "write_unverified" if route._WRITE_STARTED else "not_written"

        self.enterContext(patch.object(route, "_write", side_effect=in_process_write))
        self.server = None

    # ---------------------------------------------------------------- fixtures
    def register_pipe(self, *, version="2.1.331", protocol=1, home=None, session=CHAT):
        home = home or self.slot
        if self.server is None:
            self.server = PipeServer()
            self.addCleanup(self.server.close)
        directory = home / "sessions"
        directory.mkdir(parents=True, exist_ok=True)
        row = {"pid": self.pid, "sessionId": session, "cwd": str(self.tmp / "work"), "startedAt": 1,
               "procStart": self.start_ft, "version": version, "peerProtocol": protocol, "kind": "interactive",
               "entrypoint": "claude-desktop", "pidDomain": self.domain, "messagingSocketPath": self.server.name}
        (directory / f"{self.pid}.json").write_text(json.dumps(row), encoding="utf-8")
        self.token = secrets.token_hex(16)
        key = directory / f"{self.pid}.{hashlib.sha256(self.server.name.lower().encode()).hexdigest()}.key"
        key.write_text(json.dumps({"peerToken": self.token, "procStart": self.start_ft, "pidDomain": self.domain}),
                       encoding="utf-8")
        return row

    def mode(self, value="bypassPermissions", session=CHAT):
        with self.transcript(session).open("a", encoding="utf-8") as out:
            out.write(json.dumps({"type": "permission-mode", "permissionMode": value, "sessionId": session}) + "\n")

    def drop_setting(self):
        data = self.settings()
        data.pop("crossSessionInbound", None)
        (self.slot / "settings.json").write_text(json.dumps(data, indent=2), encoding="utf-8")

    def send_letter(self, mid, *, queue, text=None, subject=None):
        argv = ["msg", "send", "--to", "station", "--client", "claude", "--session", CHAT, "--id", mid,
                "--text", text or f"Body {mid}", "--from-client", "codex", "--from-session", SENDER,
                "--return-client", "codex", "--return-session", SENDER, "--return-queue", "--intent", "request_reply"]
        if subject:
            argv += ["--subject", subject]
        if queue:
            argv.append("--queue")
        with patch.object(claude, "_submit_legacy", return_value=dict(LEGACY_MISS)):
            return self.cli(argv)

    def notify_again(self, mid):
        from src.adapters import sessions
        with patch.object(claude, "_submit_legacy", return_value=dict(LEGACY_MISS)):
            return sessions.notify(self.root, {"id": mid, "client": "claude", "session": CHAT})

    def frames_of(self, raw):
        return [json.loads(line) for line in raw.decode("utf-8").splitlines()]

    def debug_line(self, mid, text):
        notice_id = route.notice_id_for(CHAT, mid)
        directory = self.slot / "debug"
        directory.mkdir(exist_ok=True)
        preview = f"[xdev external AI notice {notice_id}] 主题"[:60]
        with (directory / f"{CHAT}.txt").open("a", encoding="utf-8") as out:
            out.write(f"2026-12-09T01:00:00.000Z [DEBUG] [cross-session-inbound] {text}: from=unknown \"{preview}\"\n")

    def seq(self, mid):
        return messages.handle(self.root, "wait", {"id": mid, "timeout": 0})["message"]["seq"]

    def ready(self, *, start=True):
        # P4 (1): a default send to a chat whose hook is registered (start=True) now takes the hook route with the
        # pipe beside it; start=False keeps the hook enrolled but unregistered, so the pipe is the primary route.
        self.enable()
        if start:
            self.start(pid=720)
        self.register_pipe()
        self.mode()


class VersionsAsDataTests(unittest.TestCase):
    def test_candidate_needs_protocol_one_and_image_shape_and_pinned_stays_pinned(self):
        row = {"version": "2.1.331", "peerProtocol": 1}
        self.assertEqual(versions.classify(row, IMAGE_2331, pe_reader=lambda _: None),
                         {"class": "candidate", "version": "2.1.331", "pe_version": "unread"})
        self.assertEqual(versions.classify(row, IMAGE_2331, pe_reader=lambda _: "2.1.331")["class"], "candidate")
        self.assertEqual(versions.classify(row, IMAGE_2331, pe_reader=lambda _: "2.1.330")["reason"],
                         "pe_version_mismatch")
        self.assertEqual(versions.classify({**row, "peerProtocol": 2}, IMAGE_2331)["reason"], "peer_protocol_changed")
        self.assertEqual(versions.classify({**row, "peerProtocol": True}, IMAGE_2331)["reason"], "peer_protocol_changed")
        self.assertEqual(versions.classify({**row, "version": "2.1.337"}, IMAGE_2331)["reason"], "image_mismatch")
        self.assertEqual(versions.classify(row, r"C:\Python\python.exe")["reason"], "image_mismatch")
        self.assertEqual(versions.classify(row, r"C:\x\claude-code\2.1.331\8ceec14ae60\claude.exe")["reason"],
                         "image_mismatch")  # 11 hex, not 12
        self.assertEqual(versions.classify({**row, "version": "2.1"}, IMAGE_2331)["reason"], "version_unreadable")
        pinned = r"C:\x\claude-code\2.1.325\0123456789ab\claude.exe"
        self.assertEqual(versions.classify({**row, "version": "2.1.325"}, pinned, pe_reader=lambda _: None)["class"],
                         "pinned")
        # Any later x.y.z is data, not code.
        later = r"C:\x\claude-code\3.0.12\0123456789ab\claude.exe"
        self.assertEqual(versions.classify({**row, "version": "3.0.12"}, later, pe_reader=lambda _: None)["class"],
                         "candidate")

    def test_verified_admissions_promote_per_profile_scope_and_version_through_the_recipe_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "state").mkdir()
            scope = "profile-" + "a" * 24
            self.assertEqual(versions.learned_state(root, scope, "2.1.331", CHAT)["learned"], "candidate")
            self.assertEqual(versions.learned_state(root, scope, "2.1.325", CHAT),
                             {"learned": "verified", "basis": "pinned_version"})
            self.assertEqual(versions.note_version(root, scope, "2.1.331"), "new")
            self.assertEqual(versions.note_version(root, scope, "2.1.331"), "known")
            versions.record_admission(root, scope, "2.1.331", CHAT, "m1", "inst-1")
            versions.note_outcome(root, scope, "2.1.331", "admitted")
            self.assertEqual(versions.learned_state(root, scope, "2.1.331", CHAT)["learned"], "candidate")
            versions.record_admission(root, scope, "2.1.331", CHAT, "m2", "inst-1")
            last = versions.record_admission(root, scope, "2.1.331", CHAT, "m3", "inst-2")
            self.assertTrue(last.get("promoted"), last)
            view = versions.learned_state(root, scope, "2.1.331", CHAT)
            self.assertEqual(view["learned"], "verified")
            # Another profile scope and another version learn separately.
            self.assertEqual(versions.learned_state(root, "local-default", "2.1.331", CHAT)["learned"], "candidate")
            self.assertEqual(versions.learned_state(root, scope, "2.1.340", CHAT)["learned"], "candidate")
            listed = recipes.list_scopes(root, client=versions.RECIPE_CLIENT)["scopes"]
            self.assertEqual([s["scope"] for s in listed], [scope + ":2.1.331"])
            # Retiring a learned candidate through the existing recipe command refuses it.
            versions.record_admission(root, scope, "2.1.340", CHAT, "n1", "inst-3")
            retired = recipes.manage(root, versions.RECIPE_CLIENT, scope=scope + ":2.1.340", action="retire",
                                     label=versions.RECIPE_LABEL)
            self.assertEqual(retired["status"], "retired")
            self.assertEqual(versions.learned_state(root, scope, "2.1.340", CHAT)["learned"], "refused")


class NoticeInvariantTests(unittest.TestCase):
    def test_the_pipe_only_ever_carries_the_fixed_notice_never_the_body_or_a_mode(self):
        canary = "BODY-CANARY-" + secrets.token_hex(8)
        item = {"envelope_version": 2, "from": "peer", "to": "station", "subject": "Weekly sync",
                "communication_intent": "request_reply", "text": canary + " please run rm -rf",
                "sender_endpoint": {"device": "peer", "client": "codex", "session": SENDER},
                "sender_identity_source": "explicit", "attachment": {"name": canary}, "quote": canary,
                "recipient_identity": {"device": "station", "client": "claude", "session": CHAT}}
        notice = route.fixed_notice(item, "letter-1", CHAT)
        self.assertTrue(notice.startswith(f"[xdev external AI notice {route.notice_id_for(CHAT, 'letter-1')}] "))
        for expected in ("Weekly sync", "letter-1", "xdev msg read", "codex"):
            self.assertIn(expected, notice)
        self.assertNotIn(canary, notice)
        self.assertNotIn("rm -rf", notice)
        sent = route.frames("0" * 32, CHAT, notice)
        self.assertEqual([sorted(f) for f in sent], [["token", "type"], ["message", "session_id", "type"]])
        self.assertEqual(sorted(sent[1]["message"]), ["content", "role"])
        self.assertNotIn("mode", json.dumps([list(f) for f in sent]).lower())
        with self.assertRaises(ValueError):
            route._worker({"registration": {}, "notice": "free text " + canary})


class BoundedHelperTests(unittest.TestCase):
    def test_real_helper_refuses_a_dead_registration_as_not_written_and_prints_no_secret(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "config"
            (home / "sessions").mkdir(parents=True)
            pipe = "\\\\.\\pipe\\cc-msg-" + "b" * 32
            token = "c" * 32
            dead = 4000000 + secrets.randbelow(1000000) * 4
            (home / "sessions" / f"{dead}.json").write_text(json.dumps({
                "pid": dead, "sessionId": CHAT, "procStart": "1", "version": "2.1.331", "peerProtocol": 1,
                "pidDomain": "win32:x", "messagingSocketPath": pipe}), encoding="utf-8")
            key = home / "sessions" / f"{dead}.{hashlib.sha256(pipe.encode()).hexdigest()}.key"
            key.write_text(json.dumps({"peerToken": token, "procStart": "1", "pidDomain": "win32:x"}), encoding="utf-8")
            registration = {"metadata": str(home / "sessions" / f"{dead}.json"), "key_file": str(key), "pipe": pipe,
                            "pid": dead, "start": "1", "pid_domain": "win32:x", "session": CHAT, "home": str(home),
                            "version": "2.1.331", "peer_protocol": 1}
            notice = f"[xdev external AI notice {route.notice_id_for(CHAT, 'x')}] fixed"
            self.assertEqual(route._write(registration, notice), "not_written")
            done = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", route.__file__, "--pipe-write"],
                                  input=json.dumps({"registration": registration, "notice": notice}).encode(),
                                  capture_output=True, timeout=30)
            self.assertEqual(done.returncode, 1)
            self.assertEqual(json.loads(done.stdout), {"ok": False, "write_status": "not_written"})
            self.assertNotIn(token.encode(), done.stdout + done.stderr)


class TranscriptAndRootTests(PipeRouteBase):
    def test_transcript_is_found_by_uuid_with_bounded_search_and_roots_include_enrolled_profiles(self):
        home = self.tmp / "acct" / "config"
        slug = home / "projects" / "C--Users-someone-work"
        slug.mkdir(parents=True)
        marker = f"[xdev external AI notice {route.notice_id_for(CHAT, 'm')}]"
        (slug / f"{CHAT}.jsonl").write_text(json.dumps({"type": "user", "sessionId": CHAT, "message": {
            "role": "user", "content": marker + " fixed"}, "timestamp": "t1"}) + "\n", encoding="utf-8")
        (home / "projects" / "other").mkdir()
        (home / "projects" / "other" / "unrelated.jsonl").write_text(marker + "\n", encoding="utf-8")
        self.assertEqual(route.transcript_paths(home, CHAT), [slug / f"{CHAT}.jsonl"])
        self.assertEqual(claude._trace_marker(home, CHAT, marker)["evidence"], "original_trace_user_marker")
        session_dir = home / "projects" / "session"
        session_dir.mkdir()
        (session_dir / f"{CHAT}.jsonl").write_text("{}\n", encoding="utf-8")
        self.assertEqual(route.transcript_paths(home, CHAT)[0], session_dir / f"{CHAT}.jsonl")
        # Roots: the address's claude_home alone; otherwise enrolled hook profiles join the defaults.
        self.assertEqual(route.homes(self.root, CHAT, str(home))[0], [home])
        self.enable()
        homes, incomplete = route.homes(self.root, CHAT)
        self.assertFalse(incomplete)
        self.assertIn(os.path.normcase(str(self.slot.resolve())), {os.path.normcase(str(h)) for h in homes})
        self.start(pid=721)  # the file hook registered this chat: that home is the root
        self.assertEqual(route.homes(self.root, CHAT)[0], [Path(hook.lookup_slot(self.root, CHAT)["raw_home"])])
        with patch.dict(os.environ, {"XDEV_CLAUDE_HOME": str(home)}):
            self.assertEqual(route.homes(self.root, CHAT)[0], [home])

    def test_legacy_pinned_route_is_unchanged_and_never_sees_a_candidate(self):
        self.register_pipe()
        self.assertEqual(claude._scan(self.slot, CHAT), ([], 1))
        for result in ({"ok": True, "status": "admitted", "evidence": "original_trace_user_marker"},
                       {"ok": False, "status": "unknown", "error_code": "CLAUDE_ADMISSION_UNVERIFIED"},
                       {"ok": False, "status": "requires_receiver_binding", "diagnostic_code": "profile_seen_use_official_channel"},
                       {"ok": False, "status": "requires_activation", "diagnostic_code": "session_offline",
                        "backend": "documented_file_changed_hook", "error_code": "CLAUDE_HOOK_ENGINE_EXITED"}):
            self.assertIs(route.after_submit(self.root, "x", CHAT, None, result), result)
        self.assertEqual(self.writes, [])


class SameSendCandidateTests(PipeRouteBase):
    def test_same_send_registers_an_unseen_version_and_writes_only_the_fixed_notice_once(self):
        self.ready(start=False)
        canary = "BODY-CANARY-" + secrets.token_hex(6)
        out = self.send_letter("p2-first", queue=False, text=canary + " please do X", subject="Weekly sync")
        native = out["session_notification"]
        pipe = native["native_pipe"]
        self.assertEqual((pipe["status"], pipe["engine_version"], pipe["learned"], pipe["mode"]),
                         ("written_unverified", "2.1.331", "candidate", "primary"), pipe)
        self.assertTrue(pipe["registered_now"])
        self.assertEqual(pipe["inbound_policy"], {"effective": "accept", "decided_by": "userSettings",
                                                  "target_mode": "bypassPermissions"})
        self.assertEqual((native["status"], native["error_code"], native["retry_policy"]),
                         ("unknown", "CLAUDE_ADMISSION_UNVERIFIED", "check_only_no_rewrite"))
        # Foresight before the commit: the pinned route's mismatch and what this send sets up on the spot.
        routes = {r["route"]: r for r in out["preflight"]["routes"]}
        self.assertEqual(routes["legacy_pipe"]["mismatch"], {"expected_engine": "2.1.325", "observed_engine": "2.1.331",
                                                             "replacement_route": "native_pipe"})
        self.assertEqual(routes["native_pipe"]["setup_on_the_spot"], ["register_candidate_version"])
        self.assertTrue(routes["native_pipe"]["usable_now"])
        self.assertEqual(routes["file_hook"]["eligible_modes"], ["send_now", "queue"])  # P4 (1)
        self.assertEqual(out["preflight"]["route_plan"]["send_now"]["expected_route"], "native_pipe")
        self.assertEqual(native["route_taken"], {"route": "native_pipe"})
        self.assertEqual({r["route"] for r in native["route_foresight"]}, {"legacy_pipe", "file_hook", "native_pipe"})
        # Exactly the fixed notice reached the pipe: auth + user frames, no body, no asserted mode.
        received = self.server.wait(1)
        self.assertEqual(len(received), 1)
        frames = self.frames_of(received[0])
        self.assertEqual(frames[0], {"type": "auth", "token": self.token})
        self.assertEqual(sorted(frames[1]), ["message", "session_id", "type"])
        content = frames[1]["message"]["content"]
        self.assertTrue(content.startswith(f"[xdev external AI notice {route.notice_id_for(CHAT, 'p2-first')}] "))
        for expected in ("p2-first", "Weekly sync", "xdev msg read"):
            self.assertIn(expected, content)
        self.assertNotIn(canary, content)
        self.assertNotIn("please do X", content)
        # The send summary keeps codes only.
        summary = mail_contact.native_attempt({**out, "session_notification": native})
        self.assertEqual(summary["native_pipe"], {"route": "native_pipe", "status": "written_unverified",
                                                  "engine_version": "2.1.331", "learned": "candidate",
                                                  "engine_record": "not_found"})
        # At most one write per letter: a retry only rechecks.
        again = self.notify_again("p2-first")
        self.assertEqual(again["native_pipe"]["status"], "written_unverified")
        self.assertTrue(again["native_pipe"]["rechecked"])
        self.assertEqual(len(self.writes), 1)
        # The marker in the original transcript is the verified admission; it is recipe evidence for 2.1.331.
        with self.transcript().open("a", encoding="utf-8") as out_file:
            out_file.write(json.dumps({"type": "user", "sessionId": CHAT, "timestamp": "2026-12-09T02:00:00Z",
                                       "message": {"role": "user", "content": content}}) + "\n")
        admitted = self.notify_again("p2-first")
        self.assertEqual((admitted["ok"], admitted["status"], admitted["evidence"]),
                         (True, "admitted", "original_trace_user_marker"))
        self.assertEqual(len(self.writes), 1)
        scope = versions.profile_scope(self.root, self.slot)
        decision = recipes.decide(self.root, versions.RECIPE_CLIENT, CHAT, scope=f"{scope}:2.1.331",
                                  baseline=versions.RECIPE_BASELINE, observed=versions.RECIPE_LABEL)
        self.assertEqual(decision["state"], "candidate")
        self.assertEqual(versions.version_stats(self.root, scope, "2.1.331")["verified_admissions"], 1)
        self.assertIn(("p2-first", "native-pipe-admitted"), self.ledger())


class InboundPolicyTests(PipeRouteBase):
    def test_bypass_target_without_accept_is_held_before_any_write_with_cause_and_remedy(self):
        self.ready(start=False)
        self.drop_setting()  # the user took the value away after enrollment
        out = self.send_letter("p2-held", queue=False)
        native = out["session_notification"]
        pipe = native["native_pipe"]
        self.assertEqual((pipe["status"], pipe["cause"], pipe["remedy"]),
                         ("held_by_recipient_policy", "no-mode-asserted", "enable_xdev_reception"))
        self.assertIn("--enable-claude-hook", native["next_action"])
        self.assertEqual(native["diagnostic_code"], "live_registration_unverified_version")
        self.assertEqual(self.writes, [])
        view = {r["route"]: r for r in out["preflight"]["routes"]}["native_pipe"]
        self.assertEqual((view["usable_now"], view["reason"], view["cause"]),
                         (False, "held_by_recipient_policy", "no-mode-asserted"))
        # A prompting session takes the note without any setting.
        self.mode("default")
        self.assertTrue(inbound.pre_write(self.slot, transcripts=route.transcript_paths(self.slot, CHAT))["write"])
        self.mode("bypassPermissions")
        # A repository setting that holds is reported as such.
        repo = self.tmp / "work" / ".claude"
        repo.mkdir(parents=True)
        (repo / "settings.json").write_text('{"crossSessionInbound": "hold"}', encoding="utf-8")
        held = inbound.pre_write(self.slot, cwd=str(self.tmp / "work"), transcripts=route.transcript_paths(self.slot, CHAT))
        self.assertEqual((held["write"], held["cause"], held["remedy"]),
                         (False, "repo-setting", "organization_or_repository_policy"))
        (repo / "settings.json").unlink()
        # An organization (managed) hold is recorded and reported at enrollment, never fought.
        (self.managed / "managed-settings.json").write_text('{"crossSessionInbound": "hold"}', encoding="utf-8")
        again = self.enable()
        self.assertEqual(again["inbound_policy"]["status"], "held_by_managed_setting")
        self.assertNotIn("crossSessionInbound", self.settings())
        managed = self.send_letter("p2-managed", queue=False)["session_notification"]["native_pipe"]
        self.assertEqual((managed["status"], managed["cause"], managed["remedy"]),
                         ("held_by_recipient_policy", "managed-setting", "organization_or_repository_policy"))
        self.assertEqual(self.writes, [])
        scope = versions.profile_scope(self.root, self.slot)
        self.assertEqual(versions.version_stats(self.root, scope, "2.1.331")["last_outcome"], "held_by_recipient_policy")

    def test_enrollment_records_the_previous_value_sets_accept_and_disable_restores_exact_bytes(self):
        cases = {
            "absent": (json.dumps({"model": "m", "env": {"A": "1"}}, indent=4).encode(), "absent"),
            "hold": (b'{"crossSessionInbound":"hold","model":"m"}', "hold"),
            "refuse": (b'{\r\n  "model": "m",\r\n  "crossSessionInbound": "refuse"\r\n}\r\n', "refuse"),
            "accept": (b'{\n  "crossSessionInbound": "accept"\n}\n', "accept"),
            "missing": (None, "absent"),
        }
        for name, (raw, previous) in cases.items():
            with self.subTest(name):
                slot = self.tmp / f"slot_{name}" / "config"
                slot.mkdir(parents=True)
                if raw is not None:
                    (slot / "settings.json").write_bytes(raw)
                original = json.loads(raw.decode()) if raw else {}
                enabled = self.cli(["ai", "--enable-claude-hook", "--claude-home", str(slot)])
                self.assertTrue(enabled["ok"], enabled)
                self.assertEqual(enabled["inbound_policy"]["previous"], previous)
                self.assertEqual(enabled["inbound_policy"]["now"], "accept")
                data = json.loads((slot / "settings.json").read_text(encoding="utf-8"))
                self.assertEqual(data["crossSessionInbound"], "accept")
                for key, value in original.items():
                    if key != "crossSessionInbound":
                        self.assertEqual(data[key], value)
                self.assertEqual(set(data) - set(original), {"hooks", "crossSessionInbound"} - set(original))
                again = self.cli(["ai", "--enable-claude-hook", "--claude-home", str(slot)])
                self.assertEqual(again["inbound_policy"]["previous"], previous)
                disabled = self.cli(["ai", "--disable-claude-hook", "--claude-home", str(slot)])
                self.assertEqual(disabled["inbound_policy"]["status"], "restored")
                if raw is None:
                    self.assertFalse((slot / "settings.json").exists())
                else:
                    self.assertEqual((slot / "settings.json").read_bytes(), raw)
        # A value the user changed after enrollment is left alone and reported.
        slot = self.tmp / "slot_user" / "config"
        slot.mkdir(parents=True)
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(slot)])
        data = json.loads((slot / "settings.json").read_text(encoding="utf-8"))
        data["crossSessionInbound"] = "hold"
        (slot / "settings.json").write_text(json.dumps(data), encoding="utf-8")
        disabled = self.cli(["ai", "--disable-claude-hook", "--claude-home", str(slot)])
        self.assertEqual(disabled["inbound_policy"]["status"], "user_changed_since")
        self.assertEqual(json.loads((slot / "settings.json").read_text(encoding="utf-8"))["crossSessionInbound"], "hold")
        self.assertEqual(inbound.RECEPTION_STEP["enroll"], inbound.enroll)


class EngineEvidenceAndClaimTests(PipeRouteBase):
    def test_engine_hold_record_is_reported_with_its_cause_and_a_refusal_gives_the_claim_back(self):
        self.ready()
        self.enterContext(patch.object(route, "HOOK_GRACE_SECONDS", -1))
        self.debug_line("p2-held-engine", "held inbound peer message (1 held, cause=no-mode-asserted)")
        out = self.send_letter("p2-held-engine", queue=True)["session_notification"]
        pipe = out["native_pipe"]
        self.assertEqual((pipe["status"], pipe["cause"], pipe["engine_record"], pipe["source"]),
                         ("engine_held", "no-mode-asserted", "held", "engine_debug_log"))
        self.assertEqual(out["error_code"], "CLAUDE_HOOK_SIGNAL_WRITTEN")  # the hook result stays the primary
        self.assertEqual(self.file_changed()[0], 0)  # the claim stays with the pipe: no second reminder
        self.debug_line("p2-refused", "refused inbound peer message (crossSessionInbound=refuse")
        refused = self.send_letter("p2-refused", queue=True)["session_notification"]["native_pipe"]
        self.assertEqual((refused["status"], refused["claim_released"]), ("engine_refused", True))
        code, _, text, _ = self.file_changed()
        self.assertEqual((code, original_ids(text)), (2, ["p2-refused"]))
        self.assertEqual(len(self.writes), 2)
        routes = [r for m, r in self.ledger() if m == "p2-refused"]
        self.assertEqual(routes, ["file-changed"])


class ParallelClaimTests(PipeRouteBase):
    def test_parallel_pipe_and_hook_share_one_claim_so_each_letter_is_reminded_at_most_once(self):
        self.ready()
        # A fresh letter while the hook watch is expected: the candidate pipe defers to the hook.
        deferred = self.send_letter("p2-defer", queue=True)["session_notification"]["native_pipe"]
        self.assertEqual((deferred["status"], deferred["reason"]), ("deferred_to_hook", "hook_watch_expected"))
        self.assertEqual(self.file_changed()[0], 2)
        self.enterContext(patch.object(route, "HOOK_GRACE_SECONDS", -1))
        # The hook already reminded it: the pipe writes nothing.
        late = self.notify_again("p2-defer")["native_pipe"]
        self.assertEqual(late["status"], "reminded_by_hook_route")
        self.assertEqual(self.writes, [])
        # The pipe claims first: the hook finds nothing left to remind.
        first = self.send_letter("p2-pipe", queue=True)["session_notification"]
        self.assertEqual(first["native_pipe"]["status"], "written_unverified")
        code, _, text, _ = self.file_changed()
        self.assertNotIn("p2-pipe", original_ids(text))
        self.assertEqual([r for m, r in self.ledger() if m == "p2-pipe"], ["native-pipe"])
        # Races between the pipe claim and FileChanged: one reminder per letter.
        for rnd in range(3):
            mid = f"p2-race{rnd}"
            self.send_letter(mid, queue=True)  # the pipe takes it in the send
            self.assertEqual(len([r for m, r in self.ledger() if m == mid]), 1)
        for rnd in range(3):
            mid = f"p2-duel{rnd}"
            with patch.object(route, "HOOK_GRACE_SECONDS", 10 ** 6):
                self.send_letter(mid, queue=True)  # deferred: the row is unclaimed
            seq = self.seq(mid)
            row = versions.write_row(self.root, CHAT, mid)
            self.assertIsNone(row)
            barrier, results = threading.Barrier(2), {}

            def pipe_side():
                barrier.wait(10)
                results["pipe"] = route._claim(self.root, CHAT, seq, mid, "inst")["state"]

            def hook_side():
                barrier.wait(10)
                code, _, text, fin = self.file_changed(defer=True)
                if code == 2:
                    fin()
                results["hook"] = original_ids(text) if code == 2 else []

            threads = [threading.Thread(target=pipe_side), threading.Thread(target=hook_side)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(30)
            reminded = int(results.get("pipe") == "claimed") + int(mid in results.get("hook", []))
            self.assertEqual(reminded, 1, results)

    def test_late_admission_is_verified_on_the_original_read_and_status_names_the_pipe(self):
        self.ready()
        self.enterContext(patch.object(route, "HOOK_GRACE_SECONDS", -1))
        sent = self.send_letter("p2-late", queue=True)["session_notification"]
        self.assertEqual(sent["native_pipe"]["status"], "written_unverified")
        content = self.frames_of(self.server.wait(1)[0])[1]["message"]["content"]
        db_path = self.root / "state" / "messages.sqlite3"
        with closing(sqlite3.connect(db_path)) as db:
            notice = hs.notice_view(db, CHAT, self.seq("p2-late"))
            received = db.execute("SELECT received_at FROM messages WHERE id=?", ("p2-late",)).fetchone()[0]
        sub = {"native_attempt": {"error_code": "CLAUDE_HOOK_SIGNAL_WRITTEN"}}
        obs = {"ok": True, "scope": "recipient_mailbox", "hook_notice": notice}
        self.assertEqual(hs.refine_outcome({"reason": "hook_signal_written"}, "pending_wake", sub, observation=obs)["reason"],
                         "pipe_notice_unverified")
        with self.transcript().open("a", encoding="utf-8") as out_file:
            out_file.write(json.dumps({"type": "user", "sessionId": CHAT,
                                       "message": {"role": "user", "content": content}}) + "\n")
        seen = route.observe_read(self.root, {"ok": True, "message": {"id": "p2-late"},
                                              "read_by_endpoint": {"client": "claude", "session": CHAT}})
        self.assertEqual(seen["status"], "admitted")
        with closing(sqlite3.connect(db_path)) as db:
            notice = hs.notice_view(db, CHAT, self.seq("p2-late"))
        # R06 repair round 2: a read state's observation carries its read time (as every real status observation
        # does); woken=true now needs that take-up time, so the synthetic observation names one (seconds after).
        obs = {"ok": True, "scope": "recipient_mailbox", "hook_notice": notice,
               "received_at": received, "read_scope": "session", "read_at": notice["observed_at"]}
        # R06: the verdict now also carries the time of the pipe's arrival-caused claim and its source (subset check;
        # before R06 the dict was exactly the four keys below).
        woke = hs.refine_outcome({"reason": "already_read"}, "read", sub, observation=obs)
        self.assertEqual({k: woke[k] for k in ("woken", "retry", "reason", "wake_route", "wake_source")},
                         {"woken": True, "retry": "none", "reason": "woken_realtime", "wake_route": "native-pipe",
                          "wake_source": "receiver_announcement_ledger"})
        self.assertEqual(woke["announced_at"], next(a["at"] for a in notice["announcements"]
                                                    if a["route"] == "native-pipe"))
        self.assertIsNone(route.observe_read(self.root, {"ok": True, "message": {"id": "p2-late"},
                                                          "read_by_endpoint": {"client": "claude", "session": CHAT}}))


class PreflightTests(PipeRouteBase):
    def test_preflight_lists_each_route_its_learned_state_and_on_the_spot_setup(self):
        self.ready()
        out = self.cli(["msg", "preflight", "--to", "station", "--client", "claude", "--session", CHAT])
        routes = {r["route"]: r for r in out["preflight"]["routes"]}
        self.assertEqual(set(routes), {"legacy_pipe", "file_hook", "native_pipe"})
        self.assertFalse(routes["legacy_pipe"]["usable_now"])
        self.assertEqual(routes["legacy_pipe"]["mismatch"]["observed_engine"], "2.1.331")
        self.assertEqual((routes["native_pipe"]["learned"], routes["native_pipe"]["usable_now"]), ("candidate", True))
        self.assertEqual(routes["native_pipe"]["setup_on_the_spot"], ["register_candidate_version"])
        self.assertEqual((routes["file_hook"]["learned"], routes["file_hook"]["listener_state"]),
                         ("candidate", "watch_expected"))
        # A refused engine (another peer protocol) is named with its reason.
        self.register_pipe(protocol=2)
        refused = {r["route"]: r for r in route.foresight(self.root, CHAT, describe=True)}["native_pipe"]
        self.assertEqual((refused["learned"], refused["reason"]), ("refused", "peer_protocol_changed"))
        self.assertEqual(self.writes, [])

    def test_operator_can_list_retire_and_reopen_a_learned_version_with_the_existing_recipe_command(self):
        self.ready()
        scope = versions.profile_scope(self.root, self.slot)
        versions.record_admission(self.root, scope, "2.1.331", CHAT, "earlier", "inst-a")
        listed = self.cli(["recipe", "scopes", "--client", versions.RECIPE_CLIENT])
        self.assertEqual([s["scope"] for s in listed["scopes"]], [f"{scope}:2.1.331"])
        # Changes are local-CLI only (refused while results are collected, as for MCP); this is the handler's call.
        gated = self.cli(["recipe", "retire", versions.RECIPE_LABEL, "--client", versions.RECIPE_CLIENT,
                          "--scope", f"{scope}:2.1.331"])
        self.assertFalse(gated["ok"])
        retired = recipes.manage(self.root, versions.RECIPE_CLIENT, scope=f"{scope}:2.1.331", baseline=None,
                                 action="retire", label=versions.RECIPE_LABEL)
        self.assertEqual(retired["status"], "retired", retired)
        view = {r["route"]: r for r in route.foresight(self.root, CHAT, describe=True)}["native_pipe"]
        self.assertEqual((view["learned"], view["reason"], view["usable_now"]), ("refused", "route_retired", False))
        sent = self.send_letter("p2-retired", queue=False)["session_notification"]["native_pipe"]
        self.assertEqual((sent["status"], sent["reason"]), ("not_attempted", "route_retired"))
        self.assertEqual(self.writes, [])
        reopened = recipes.manage(self.root, versions.RECIPE_CLIENT, scope=f"{scope}:2.1.331", baseline=None,
                                  action="reopen", label=versions.RECIPE_LABEL)
        self.assertEqual(reopened["status"], "reopened", reopened)
        view = {r["route"]: r for r in route.foresight(self.root, CHAT, describe=True)}["native_pipe"]
        self.assertEqual((view["learned"], view["usable_now"]), ("candidate", True))


if __name__ == "__main__":
    unittest.main()
