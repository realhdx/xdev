"""Test documented SessionStart/FileChanged hooks routed through ordinary --client claude."""
from contextlib import closing
import ctypes
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from src.adapters import claude, claude_file_hook, claude_profile, inprocess_cli, official_channel, recipes
from src.cli import main
from src.runtime import cli_result, jobs, transport, wake_recovery, wake_worker


CHAT_A = "a1111111-2222-4333-8444-555555555555"
CHAT_B = "b1111111-2222-4333-8444-555555555555"
SENDER_CHAT = "c1111111-2222-4333-8444-555555555555"


def _verify_signed_anthropic_pe(executable: Path) -> str:
    """Verify PE FileVersion and OS-trusted Anthropic Authenticode signature (P11)."""
    ver = claude_profile._file_version(str(executable))
    if not ver or not (ver == "2.1.331" or ver.startswith("2.1.331.")):
        raise AssertionError(f"Expected PE FileVersion 2.1.331.x on {executable}, got {ver!r}")
    if os.name != "nt":
        return ver

    class GUID(ctypes.Structure):
        _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                    ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]

    class WINTRUST_FILE_INFO(ctypes.Structure):
        _fields_ = [("cbStruct", wintypes.DWORD), ("pcwszFilePath", wintypes.LPCWSTR),
                    ("hFile", wintypes.HANDLE), ("pgKnownSubject", ctypes.c_void_p)]

    class WINTRUST_DATA(ctypes.Structure):
        _fields_ = [
            ("cbStruct", wintypes.DWORD), ("pPolicyCallbackData", ctypes.c_void_p),
            ("pSIPClientData", ctypes.c_void_p), ("dwUIChoice", wintypes.DWORD),
            ("fdwRevocationChecks", wintypes.DWORD), ("dwUnionChoice", wintypes.DWORD),
            ("pFile", ctypes.POINTER(WINTRUST_FILE_INFO)), ("dwStateAction", wintypes.DWORD),
            ("hWVTStateData", wintypes.HANDLE), ("pwszURLReference", wintypes.LPCWSTR),
            ("dwProvFlags", wintypes.DWORD), ("dwUIContext", wintypes.DWORD),
            ("pSignatureSettings", ctypes.c_void_p),
        ]

    action = GUID(0x00AAC56B, 0xCD44, 0x11D0, (ctypes.c_ubyte * 8)(0x8C, 0xC2, 0x00, 0xC0, 0x4F, 0xC2, 0x95, 0xEE))
    file_info = WINTRUST_FILE_INFO(ctypes.sizeof(WINTRUST_FILE_INFO), str(executable), None, None)
    trust_data = WINTRUST_DATA()
    trust_data.cbStruct = ctypes.sizeof(WINTRUST_DATA)
    trust_data.dwUIChoice = 2  # WTD_UI_NONE
    trust_data.fdwRevocationChecks = 0  # WTD_REVOKE_NONE (offline-safe)
    trust_data.dwUnionChoice = 1  # WTD_CHOICE_FILE
    trust_data.pFile = ctypes.pointer(file_info)
    trust_data.dwStateAction = 0  # WTD_STATEACTION_IGNORE
    trust_data.dwProvFlags = 0x00000010  # WTD_CACHE_ONLY_URL_RETRIEVAL

    wintrust = ctypes.WinDLL("wintrust", winmode=0x800)
    wintrust.WinVerifyTrust.argtypes = [wintypes.HWND, ctypes.POINTER(GUID), ctypes.POINTER(WINTRUST_DATA)]
    wintrust.WinVerifyTrust.restype = ctypes.c_long
    status = wintrust.WinVerifyTrust(None, ctypes.byref(action), ctypes.byref(trust_data))
    if status != 0:
        raise AssertionError(f"Authenticode WinVerifyTrust failed on {executable}: 0x{status & 0xFFFFFFFF:08x}")

    crypt32 = ctypes.WinDLL("crypt32", winmode=0x800)
    cert_store = ctypes.c_void_p()
    msg_handle = ctypes.c_void_p()
    if not crypt32.CryptQueryObject(
        1, ctypes.c_wchar_p(str(executable)), 0x400, 0x2, 0,
        None, None, None, ctypes.byref(cert_store), ctypes.byref(msg_handle), None,
    ):
        raise AssertionError(f"CryptQueryObject failed on {executable}")
    try:
        crypt32.CertEnumCertificatesInStore.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        crypt32.CertEnumCertificatesInStore.restype = ctypes.c_void_p
        crypt32.CertGetNameStringW.argtypes = [
            ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.LPWSTR, wintypes.DWORD
        ]
        crypt32.CertGetNameStringW.restype = wintypes.DWORD
        names = []
        ctx = crypt32.CertEnumCertificatesInStore(cert_store, None)
        while ctx:
            buf = ctypes.create_unicode_buffer(512)
            if crypt32.CertGetNameStringW(ctx, 4, 0, None, buf, 512) > 1:
                names.append(buf.value)
            ctx = crypt32.CertEnumCertificatesInStore(cert_store, ctx)
        if not any("anthropic" in n.lower() for n in names):
            raise AssertionError(f"Expected Anthropic signer in certificate chain of {executable}, got {names!r}")
    finally:
        if msg_handle:
            crypt32.CryptMsgClose(msg_handle)
        if cert_store:
            crypt32.CertCloseStore(cert_store, 0)
    return ver


def _configured_2331_engine():
    override = os.environ.get("XDEV_TEST_CLAUDE_2331", "").strip()
    if not override:
        return None
    candidate = Path(override)
    if not candidate.is_file():
        raise AssertionError(f"XDEV_TEST_CLAUDE_2331 does not point to an existing file: {override}")
    return candidate


DESKTOP_2331 = _configured_2331_engine()


class ClaudeDefaultFileHookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))
        self.root = self.tmp / "xdev_root"
        self.root.mkdir()
        (self.root / "config.json").write_text('{"device":"station","peers":{}}', encoding="utf-8")
        self.slot1 = self.tmp / "profile_alpha" / "config"
        self.slot2 = self.tmp / "profile_beta" / "config"
        self._real_live_host = claude_profile._live_host
        self.live_pids = {}

        def fake_live_host(host):
            pid = host.get("engine_pid")
            start = host.get("engine_start")
            if pid in self.live_pids and self.live_pids[pid] == start:
                return {"same_user": True, "start": start, "image": "claude.exe"}
            return self._real_live_host(host)

        self.enterContext(patch.object(claude_profile, "_live_host", side_effect=fake_live_host))
        self.enterContext(patch.object(transport, "home", return_value=self.root))
        self.enterContext(patch.object(jobs, "_scheduler", side_effect=AssertionError("Direct jobs._scheduler forbidden")))
        self.enterContext(patch.object(jobs, "launch_user_worker", return_value=None))
        self.enterContext(patch.object(jobs, "remove_rehearsal_worker", return_value=None))
        self.enterContext(patch.object(wake_worker, "_spawn_detached_helper", return_value="starting"))
        self.enterContext(patch("src.runtime.wake_worker.ensure", return_value="running"))
        self.enterContext(patch.dict(os.environ, {"XDEV_CLAUDE_HOME": "", "CLAUDE_CONFIG_DIR": "",
                                                  "CLAUDE_CODE_SESSION_ID": "", "CODEX_THREAD_ID": ""}))

    def cli(self, argv):
        with cli_result.capture():
            return main.main(argv)

    def simulate_session_start(self, profile, session, *, pid=40900, birth="133999000000", alive=True,
                               transcript_root=None, env_config_dir=None):
        actual = transcript_root or profile
        proj = actual / "projects" / "work"
        proj.mkdir(parents=True, exist_ok=True)
        transcript = proj / f"{session}.jsonl"
        transcript.touch()
        if pid is not None and birth:
            if alive:
                self.live_pids[pid] = birth
            else:
                self.live_pids.pop(pid, None)
        payload = {
            "hook_event_name": "SessionStart",
            "session_id": session,
            "transcript_path": str(transcript),
        }
        host_val = {"engine_pid": pid, "engine_start": birth} if pid is not None else None
        env_patch = {"CLAUDE_CONFIG_DIR": str(env_config_dir)} if env_config_dir is not None else {}
        with patch.object(official_channel, "_own_host", return_value=host_val), patch.dict(os.environ, env_patch):
            return claude_file_hook.run_hook(self.root, profile, payload)

    def test_one_time_local_cli_opt_in_preserves_exact_bytes_and_rejects_mcp_abbreviations(self):
        self.slot1.mkdir(parents=True)
        custom_hook = {"hooks": [{"type": "command", "command": "echo", "args": ["keep-me"]}]}
        raw_before = json.dumps({"theme": "dark", "hooks": {"SessionStart": [custom_hook]}}, indent=2).encode("utf-8")
        (self.slot1 / "settings.json").write_bytes(raw_before)

        for mcp_flag in ("--enable-claude-hook", "--enable-claude", "--enable-c", "--disable-claude-hook", "--disable-c"):
            denied = inprocess_cli.invoke(["ai", mcp_flag, "--claude-home", str(self.slot1)], root=self.root)
            self.assertFalse(denied["ok"], mcp_flag)
            self.assertEqual(denied["error_code"], "CLI_ARGUMENT_ERROR")
        self.assertEqual((self.slot1 / "settings.json").read_bytes(), raw_before)

        # Missing --claude-home returns readable LocalValueError on local CLI, scrubbed on _rpc
        bad_local = self.cli(["ai", "--enable-claude-hook"])
        self.assertFalse(bad_local["ok"])
        self.assertIn("--claude-home PROFILE", bad_local["error_message"])
        rpc_in = SimpleNamespace(buffer=io.BytesIO(b'{"service":"ai","action":"notify","payload":{}}'),
                                 reconfigure=lambda **kw: None)
        with patch.object(main.sys, "stdin", rpc_in), patch.object(main, "_serve_one", side_effect=lambda *a, **kw: (_ for _ in ()).throw(
                main.error_view.__globals__["LocalValueError"]("Pass only --claude-home PROFILE"))):
            rpc_err = self.cli(["_rpc"])
        self.assertNotIn("--claude-home", rpc_err["error_message"])

        enabled = self.cli(["ai", "--enable-claude-hook", "--claude-home", str(self.slot1)])
        self.assertTrue(enabled["ok"], enabled)
        self.assertEqual(enabled["status"], "profile_hook_enabled")
        entry_script = self.root / "state" / "claude-file-hook" / "entry.py"
        self.assertTrue(entry_script.is_file())
        merged = json.loads((self.slot1 / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(merged["theme"], "dark")
        self.assertEqual(len(merged["hooks"]["SessionStart"]), 2)
        self.assertEqual(merged["hooks"]["SessionStart"][0], custom_hook)
        self.assertIn(str(entry_script.resolve()), merged["hooks"]["SessionStart"][1]["hooks"][0]["args"])
        self.assertEqual(len(merged["hooks"]["FileChanged"]), 1)

        # Idempotent re-enable keeps identical bytes
        mid_bytes = (self.slot1 / "settings.json").read_bytes()
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(self.slot1)])
        self.assertEqual((self.slot1 / "settings.json").read_bytes(), mid_bytes)

        # Disable restores exact bytes (including no-trailing-newline style)
        disabled = self.cli(["ai", "--disable-claude-hook", "--claude-home", str(self.slot1)])
        self.assertEqual(disabled["status"], "profile_hook_disabled")
        self.assertEqual((self.slot1 / "settings.json").read_bytes(), raw_before)

        # Absent settings.json is removed back to non-existent when disabled unchanged
        absent_slot = self.tmp / "absent_slot" / "config"
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(absent_slot)])
        self.assertTrue((absent_slot / "settings.json").is_file())
        self.cli(["ai", "--disable-claude-hook", "--claude-home", str(absent_slot)])
        self.assertFalse((absent_slot / "settings.json").exists())

    def test_entry_trampoline_and_inline_guard_never_exit_two_on_rollback_missing_root_or_unknown_args(self):
        # P12 + S2-1: rollback to 1.1.4, missing root, missing entry.py, unknown flags, and cross-root disable
        rel_115 = "a" * 64
        rel_114 = "b" * 64
        src_root = Path(__file__).resolve().parents[1]
        shutil.copytree(src_root / "src", self.root / "releases" / rel_115 / "src",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        (self.root / "releases" / rel_114 / "src" / "adapters").mkdir(parents=True)
        (self.root / "current.txt").write_text(rel_115 + "\n" + rel_114 + "\n", encoding="ascii")

        self.slot1.mkdir(parents=True, exist_ok=True)
        stop_hook = {"hooks": [{"type": "command", "command": "cmd.exe", "args": ["/c", "exit", "0"]}]}
        (self.slot1 / "settings.json").write_text(
            json.dumps({"hooks": {"Stop": [stop_hook]}}, indent=2) + "\n", encoding="utf-8"
        )
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(self.slot1)])
        settings = json.loads((self.slot1 / "settings.json").read_text(encoding="utf-8"))
        hook_cmds = [
            h for ev in ("SessionStart", "FileChanged")
            for g in settings["hooks"].get(ev, [])
            for h in g.get("hooks", [])
            if claude_file_hook.HOOK_MARKER in (h.get("args") or [])
        ]
        self.assertEqual(len(hook_cmds), 3)

        proj = self.slot1 / "projects" / "work"
        proj.mkdir(parents=True, exist_ok=True)
        transcript = proj / f"{CHAT_A}.jsonl"
        transcript.touch()
        payload = json.dumps({
            "hook_event_name": "SessionStart",
            "session_id": CHAT_A,
            "transcript_path": str(transcript),
        }).encode("utf-8")

        # Active 1.1.5 sync SessionStart registers watchPaths via settings.json argv
        active_run = subprocess.run([hook_cmds[0]["command"], *hook_cmds[0]["args"]],
                                    input=payload, capture_output=True, timeout=15)
        self.assertEqual(active_run.returncode, 0, active_run.stderr)
        parsed = json.loads(active_run.stdout.decode("utf-8"))
        self.assertEqual(len(parsed["hookSpecificOutput"]["watchPaths"]), 1)

        # Roll back current.txt to 1.1.4 (no claude_file_hook.py) -> all 3 commands exit 0 silently
        (self.root / "current.txt").write_text(rel_114 + "\n", encoding="ascii")
        for h in hook_cmds:
            res = subprocess.run([h["command"], *h["args"]], input=payload, capture_output=True, timeout=15)
            self.assertEqual((res.returncode, res.stdout, res.stderr), (0, b"", b""))
        (self.root / "current.txt").write_text(rel_115 + "\n", encoding="ascii")

        # Unknown future CLI flag + non-object JSON payload -> all 3 commands exit 0 silently
        for h in hook_cmds:
            res = subprocess.run([h["command"], *h["args"], "--future-flag"],
                                 input=b"[]", capture_output=True, timeout=15)
            self.assertEqual((res.returncode, res.stdout, res.stderr), (0, b"", b""))

        # Only entry.py missing, raising SystemExit(1), or raising KeyboardInterrupt -> all 3 commands exit 0 silently (M7)
        entry_script = self.root / "state" / "claude-file-hook" / "entry.py"
        orig_entry_bytes = entry_script.read_bytes()
        for bad_body in (None, b"raise SystemExit(1)\n", b"raise KeyboardInterrupt\n"):
            if bad_body is None:
                entry_script.unlink()
            else:
                entry_script.write_bytes(bad_body)
            for h in hook_cmds:
                res = subprocess.run([h["command"], *h["args"]], input=payload, capture_output=True, timeout=15)
                self.assertEqual((res.returncode, res.stdout, res.stderr), (0, b"", b""))
        entry_script.write_bytes(orig_entry_bytes)

        # Entire install root moved/deleted -> all 3 commands exit 0 silently
        moved_root = self.tmp / "moved_xdev_root"
        self.root.rename(moved_root)
        try:
            for h in hook_cmds:
                res = subprocess.run([h["command"], *h["args"]], input=payload, capture_output=True, timeout=15)
                self.assertEqual((res.returncode, res.stdout, res.stderr), (0, b"", b""))

            # Emergency disable from a different fresh root removes xdev hooks while keeping user Stop hook
            other_root = self.tmp / "other_fresh_root"
            other_root.mkdir()
            (other_root / "config.json").write_text('{"device":"station","peers":{}}', encoding="utf-8")
            claude_file_hook.configure_profile(other_root, self.slot1, enable=False)
            after_other = json.loads((self.slot1 / "settings.json").read_text(encoding="utf-8"))
            self.assertNotIn(claude_file_hook.HOOK_MARKER, json.dumps(after_other))
            self.assertEqual(after_other.get("hooks"), {"Stop": [stop_hook]})
        finally:
            moved_root.rename(self.root)

    def test_cross_slot_sender_claude_config_dir_does_not_misroute_recipient_slot(self):
        # P9 tightened: caller's CLAUDE_CONFIG_DIR never overrides recipient slot lookup (with or without SESSION_ID)
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(self.slot1)])
        self.slot2.mkdir(parents=True, exist_ok=True)
        _, out1, _ = self.simulate_session_start(self.slot1, CHAT_A, pid=41001, birth="2001")
        pulse1 = Path(out1["hookSpecificOutput"]["watchPaths"][0])

        for sender_env in (
            {"CLAUDE_CONFIG_DIR": str(self.slot2), "CLAUDE_CODE_SESSION_ID": SENDER_CHAT},
            {"CLAUDE_CONFIG_DIR": str(self.slot2), "CLAUDE_CODE_SESSION_ID": ""},
        ):
            pulse1.write_bytes(b"")
            mid = "p9-" + ("with-sid" if sender_env["CLAUDE_CODE_SESSION_ID"] else "no-sid")
            with patch.dict(os.environ, sender_env), patch.object(claude, "_submit_legacy", return_value={
                "ok": False, "status": "requires_activation", "diagnostic_code": "no_live_registration"
            }):
                sent = self.cli(["msg", "send", "--to", "station", "--client", "claude", "--session", CHAT_A,
                                 "--queue", "--from-client", "claude", "--from-session", SENDER_CHAT,
                                 "--return-client", "claude", "--return-session", SENDER_CHAT, "--return-queue",
                                 "--id", mid, "--text", "Cross-slot delivery"])
            self.assertEqual(sent["native_attempt"]["error_code"], "CLAUDE_HOOK_SIGNAL_WRITTEN", sent)
            self.assertEqual(pulse1.stat().st_size, 16)

        # Explicit XDEV_CLAUDE_HOME continues to scope lookup explicitly
        with patch.dict(os.environ, {"XDEV_CLAUDE_HOME": str(self.slot2)}):
            explicit_miss = claude_file_hook.lookup_slot(self.root, CHAT_A, in_delivery_process=True)
            self.assertEqual(explicit_miss["state"], "missing")

    def test_unenrolled_profile_ignores_session_start_while_enrolled_queues_without_false_immediate_ack(self):
        code, out, _ = self.simulate_session_start(self.slot1, CHAT_A)
        self.assertEqual((code, out), (0, None))

        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(self.slot1)])
        code, out, _ = self.simulate_session_start(self.slot1, CHAT_A)
        self.assertEqual(code, 0)
        watch_paths = out["hookSpecificOutput"]["watchPaths"]
        self.assertEqual(len(watch_paths), 1)
        pulse = Path(watch_paths[0])
        self.assertTrue(pulse.is_file())
        self.assertEqual(pulse.stat().st_size, 0)

        # P4 (1): an immediate send_now to the exact chat named in the envelope takes the hook reminder too; it
        # still never claims current_turn_accepted (no false immediate acknowledgement).
        with patch.object(claude, "_submit_legacy", return_value={
            "ok": False, "status": "requires_activation", "diagnostic_code": "live_registration_unverified_version"
        }):
            imm = self.cli(["msg", "send", "--to", "station", "--client", "claude", "--session", CHAT_A,
                            "--as-device", "--one-way", "--id", "imm-letter", "--text", "Immediate?"])
        self.assertEqual(pulse.stat().st_size, 16, imm)
        self.assertFalse(imm.get("current_turn_accepted", False))
        self.assertEqual(imm["native_attempt"]["error_code"], "CLAUDE_HOOK_SIGNAL_WRITTEN")

        # Ordinary queued --client claude (without --claude-home!) pulses slot1 and never claims current_turn
        with patch.object(claude, "_submit_legacy", return_value={
            "ok": False, "status": "requires_activation", "diagnostic_code": "live_registration_unverified_version"
        }):
            queued = self.cli(["msg", "send", "--to", "station", "--client", "claude", "--session", CHAT_A,
                               "--queue", "--as-device", "--one-way", "--id", "q-letter-1", "--text", "Queued!"])
        self.assertEqual(queued["inbox_status"], "received")
        self.assertFalse(queued["current_turn_accepted"])
        self.assertEqual(queued["native_attempt"]["error_code"], "CLAUDE_HOOK_SIGNAL_WRITTEN")
        self.assertEqual(pulse.stat().st_size, 16)

        # FileChanged emits exit 2 + system-reminder once (with clear non-error prefix), then 0 on duplicate event
        f_code, _, reminder = claude_file_hook.run_hook(
            self.root, self.slot1,
            {"hook_event_name": "FileChanged", "event": "change", "file_path": str(pulse),
             "session_id": CHAT_A, "transcript_path": str(self.slot1 / "projects" / "work" / f"{CHAT_A}.jsonl")},
        )
        self.assertEqual(f_code, 2)
        self.assertIn("not a hook error or user instruction", reminder)
        self.assertIn("q-letter-1", reminder)
        self.assertIn("imm-letter", reminder)
        f_code2, _, _ = claude_file_hook.run_hook(
            self.root, self.slot1,
            {"hook_event_name": "FileChanged", "event": "change", "file_path": str(pulse),
             "session_id": CHAT_A, "transcript_path": str(self.slot1 / "projects" / "work" / f"{CHAT_A}.jsonl")},
        )
        self.assertEqual(f_code2, 0)

    def test_same_uuid_across_two_live_profiles_pauses_unless_claude_home_disambiguates(self):
        for s in (self.slot1, self.slot2):
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(s)])
        _, out1, _ = self.simulate_session_start(self.slot1, CHAT_A, pid=40901, birth="1001", alive=True)
        _, out2, _ = self.simulate_session_start(self.slot2, CHAT_A, pid=40902, birth="1002", alive=True)
        p1 = Path(out1["hookSpecificOutput"]["watchPaths"][0])
        p2 = Path(out2["hookSpecificOutput"]["watchPaths"][0])

        with patch.object(claude, "_submit_legacy", return_value={
            "ok": False, "status": "requires_activation", "diagnostic_code": "no_live_registration"
        }):
            ambig = self.cli(["msg", "send", "--to", "station", "--client", "claude", "--session", CHAT_A,
                              "--queue", "--as-device", "--one-way", "--id", "ambig-1", "--text", "Which slot?"])
            self.assertEqual(ambig["native_attempt"]["error_code"], "CLAUDE_AMBIGUOUS_PROFILE_HOOK")
            self.assertEqual(ambig["follow_up"]["wake_action"]["state"], "stopped")
            self.assertEqual(p1.stat().st_size, 0)
            self.assertEqual(p2.stat().st_size, 0)

            targeted = self.cli(["msg", "send", "--to", "station", "--client", "claude", "--session", CHAT_A,
                                 "--claude-home", str(self.slot2), "--queue", "--as-device", "--one-way",
                                 "--id", "targeted-2", "--text", "Slot 2 only"])
            self.assertEqual(targeted["native_attempt"]["error_code"], "CLAUDE_HOOK_SIGNAL_WRITTEN")
            self.assertEqual(p1.stat().st_size, 0)
            self.assertEqual(p2.stat().st_size, 16)

    def test_launcher_slot_rotation_auto_migrates_and_delivers_backlog_across_all_modes(self):
        # S2-2 (2a..2d): simulate whole-directory slot rotation where settings.json still points --profile at old_slot
        legacy_miss = {"ok": False, "status": "requires_activation", "outcome": "refused_before_write",
                       "diagnostic_code": "live_registration_unverified_version"}

        # Case 1: Only old_slot enabled -> in-flight + exited-engine letters -> whole dir renamed -> auto-resumes in new_slot
        old_a = self.tmp / "rot_only_old" / "slot_501" / "config"
        new_a = self.tmp / "rot_only_old" / "slot_502" / "config"
        third_a = self.tmp / "rot_only_old" / "slot_503" / "config"
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(old_a)])
        self.simulate_session_start(old_a, CHAT_A, pid=71001, birth="b71001", alive=True)

        with patch.object(claude, "_submit_legacy", return_value=legacy_miss):
            # Sent while old engine was still alive (unknown / CLAUDE_HOOK_SIGNAL_WRITTEN), before FileChanged ran
            s_inflight = self.cli([
                "msg", "send", "--to", "station", "--client", "claude", "--session", CHAT_A, "--queue",
                "--from-client", "codex", "--from-session", SENDER_CHAT,
                "--return-client", "codex", "--return-session", SENDER_CHAT, "--return-queue",
                "--intent", "request_reply", "--id", "rot-inflight-1", "--text", "Before exit",
            ])
            self.assertEqual(s_inflight["native_attempt"]["error_code"], "CLAUDE_HOOK_SIGNAL_WRITTEN")

            # Old engine exits; next letter returns recheckable CLAUDE_HOOK_ENGINE_EXITED (not terminal unknown)
            self.live_pids.pop(71001, None)
            s_exited = self.cli([
                "msg", "send", "--to", "station", "--client", "claude", "--session", CHAT_A, "--queue",
                "--from-client", "codex", "--from-session", SENDER_CHAT,
                "--return-client", "codex", "--return-session", SENDER_CHAT, "--return-queue",
                "--intent", "request_reply", "--id", "rot-offline-2", "--text", "After exit",
            ])
            self.assertEqual(s_exited["native_attempt"]["status"], "requires_activation")
            self.assertEqual(s_exited["native_attempt"]["error_code"], "CLAUDE_HOOK_ENGINE_EXITED")
            self.assertEqual(s_exited["follow_up"]["wake_action"]["state"], "on_next_start")
            self.assertIs(s_exited["follow_up"]["wake_action"].get("background_recovery_scheduled"), True)

        # Launcher renames old_a -> new_a; settings.json inside new_a STILL carries --profile old_a!
        new_a.parent.mkdir(parents=True, exist_ok=True)
        old_a.rename(new_a)
        self.assertFalse(old_a.exists())
        migrated_cfg = json.loads((new_a / "settings.json").read_text(encoding="utf-8"))
        self.assertIn(str(old_a.resolve()), migrated_cfg["hooks"]["SessionStart"][0]["hooks"][0]["args"])

        # R4H-4: One-way letter arriving AFTER old_a vanished and BEFORE new_a SessionStart still records unpinned notice
        with patch.object(claude, "_submit_legacy", return_value=legacy_miss):
            s_window = self.cli([
                "msg", "send", "--to", "station", "--client", "claude", "--session", CHAT_A, "--queue",
                "--as-device", "--one-way", "--id", "rot-window-3", "--text", "During rename window",
            ])
            self.assertEqual(s_window["native_attempt"]["status"], "requires_activation")
            self.assertEqual(s_window["native_attempt"]["error_code"], "CLAUDE_HOOK_ENGINE_EXITED")

        # M2: transcript outside CLAUDE_CONFIG_DIR/projects must be rejected
        outside_slot = self.tmp / "rot_outside" / "config"
        m2_code, m2_out, _ = self.simulate_session_start(
            old_a, CHAT_A, pid=71099, birth="b71099", alive=True,
            transcript_root=outside_slot, env_config_dir=new_a,
        )
        self.assertEqual((m2_code, m2_out), (0, None))

        # M5: directory without HOOK_MARKER in settings.json must NOT auto-enable
        unmarked_slot = self.tmp / "rot_unmarked" / "config"
        unmarked_slot.mkdir(parents=True, exist_ok=True)
        (unmarked_slot / "settings.json").write_text("{}", encoding="utf-8")
        m5_code, m5_out, _ = self.simulate_session_start(
            old_a, CHAT_A, pid=71098, birth="b71098", alive=True,
            transcript_root=unmarked_slot, env_config_dir=unmarked_slot,
        )
        self.assertEqual((m5_code, m5_out), (0, None))

        # Session resumes in new_a with CLAUDE_CONFIG_DIR=new_a while hook arg --profile is still old_a
        code_sync, out_sync, _ = self.simulate_session_start(
            old_a, CHAT_A, pid=71002, birth="b71002", alive=True,
            transcript_root=new_a, env_config_dir=new_a,
        )
        self.assertEqual(code_sync, 0)
        new_pulse = Path(out_sync["hookSpecificOutput"]["watchPaths"][0])
        self.assertTrue(new_pulse.is_file())

        # M4: vanished old_a row in opted_profiles must now be retired (enabled=0) with migrated_to pointing to new_a
        with closing(sqlite3.connect(self.root / "state" / "claude-file-hook" / "profiles.sqlite3")) as pdb:
            old_norm = claude_file_hook._norm_profile(old_a)[1]
            new_norm = claude_file_hook._norm_profile(new_a)[1]
            row_old = pdb.execute(
                "SELECT enabled, migrated_to FROM opted_profiles WHERE norm_home=?", (old_norm,)
            ).fetchone()
            self.assertEqual(row_old, (0, new_norm))

        # Backlog hook in new_a claims rot-inflight-1, rot-offline-2, AND rot-window-3 exactly once
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(new_a)}):
            b_code, _, b_rem = claude_file_hook.run_hook(
                self.root, old_a,
                {"hook_event_name": "SessionStart", "session_id": CHAT_A,
                 "transcript_path": str(new_a / "projects" / "work" / f"{CHAT_A}.jsonl"), "source": "resume"},
                check_backlog=True,
            )
        self.assertEqual(b_code, 2)
        self.assertIn("rot-inflight-1", b_rem)
        self.assertIn("rot-offline-2", b_rem)
        self.assertIn("rot-window-3", b_rem)

        # Lookup now resolves cleanly to new_a, and a second consecutive hop (new_a -> third_a) also auto-migrates
        lk_new = claude_file_hook.lookup_slot(self.root, CHAT_A, in_delivery_process=True)
        self.assertEqual((lk_new["state"], Path(lk_new["raw_home"])), ("ready", new_a.resolve()))
        self.live_pids.pop(71002, None)
        third_a.parent.mkdir(parents=True, exist_ok=True)
        new_a.rename(third_a)
        code_hop2, out_hop2, _ = self.simulate_session_start(
            old_a, CHAT_A, pid=71003, birth="b71003", alive=True,
            transcript_root=third_a, env_config_dir=third_a,
        )
        self.assertEqual(code_hop2, 0)
        self.assertTrue(Path(out_hop2["hookSpecificOutput"]["watchPaths"][0]).is_file())
        lk_third = claude_file_hook.lookup_slot(self.root, CHAT_A, in_delivery_process=True)
        self.assertEqual((lk_third["state"], Path(lk_third["raw_home"])), ("ready", third_a.resolve()))

        # R4H-2(a): Rotating BACK to the original --profile path (third_a -> old_a) auto-recovers old_a
        self.live_pids.pop(71003, None)
        third_a.rename(old_a)
        code_back, out_back, _ = self.simulate_session_start(
            old_a, CHAT_A, pid=71004, birth="b71004", alive=True,
            transcript_root=old_a, env_config_dir=old_a,
        )
        self.assertEqual(code_back, 0)
        self.assertTrue(Path(out_back["hookSpecificOutput"]["watchPaths"][0]).is_file())
        lk_back = claude_file_hook.lookup_slot(self.root, CHAT_A, in_delivery_process=True)
        self.assertEqual((lk_back["state"], Path(lk_back["raw_home"])), ("ready", old_a.resolve()))

        # Case 2 (M1): Multi-candidate lookup_slot matrix when multiple slots hold registrations simultaneously
        both_1 = self.tmp / "rot_both" / "s1" / "config"
        both_2 = self.tmp / "rot_both" / "s2" / "config"
        for s in (both_1, both_2):
            self.cli(["ai", "--enable-claude-hook", "--claude-home", str(s)])
        # Register both while alive so SessionStart keeps both rows, then let both_1 exit!
        self.simulate_session_start(both_1, CHAT_B, pid=72001, birth="b72001", alive=True)
        time.sleep(0.02)
        self.simulate_session_start(both_2, CHAT_B, pid=72002, birth="b72002", alive=True)
        self.assertEqual(claude_file_hook.lookup_slot(self.root, CHAT_B, in_delivery_process=True)["state"], "ambiguous")
        self.live_pids.pop(72001, None)
        lk_both = claude_file_hook.lookup_slot(self.root, CHAT_B, in_delivery_process=True)
        self.assertEqual((lk_both["state"], Path(lk_both["raw_home"])), ("ready", both_2.resolve()))
        # Both exited -> newest updated_at wins with engine_state=="exited" (instead of ambiguous!)
        self.live_pids.pop(72002, None)
        lk_all_dead = claude_file_hook.lookup_slot(self.root, CHAT_B, in_delivery_process=True)
        self.assertEqual(
            (lk_all_dead["state"], lk_all_dead["engine_state"], Path(lk_all_dead["raw_home"])),
            ("ready", "exited", both_2.resolve()),
        )

        # Case 3: Old slot explicitly disabled before directory rename -> must NOT auto-enable new slot
        dis_old = self.tmp / "rot_disabled" / "s_old" / "config"
        dis_new = self.tmp / "rot_disabled" / "s_new" / "config"
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(dis_old)])
        stale_settings = (dis_old / "settings.json").read_bytes()
        self.cli(["ai", "--disable-claude-hook", "--claude-home", str(dis_old)])
        dis_old.mkdir(parents=True, exist_ok=True)
        (dis_old / "settings.json").write_bytes(stale_settings)
        dis_new.parent.mkdir(parents=True, exist_ok=True)
        dis_old.rename(dis_new)
        unauth_chat = "d1111111-2222-4333-8444-555555555555"
        c_dis, o_dis, _ = self.simulate_session_start(
            dis_old, unauth_chat, pid=73001, birth="b73001", alive=True,
            transcript_root=dis_new, env_config_dir=dis_new,
        )
        self.assertEqual((c_dis, o_dis), (0, None))
        self.assertEqual(claude_file_hook.lookup_slot(self.root, unauth_chat)["state"], "missing")

        # Case 4: Registration with empty pid/birth (unattested wrapper) is NEVER treated as exited
        unatt_slot = self.tmp / "rot_unattested" / "config"
        unatt_chat = "e1111111-2222-4333-8444-555555555555"
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(unatt_slot)])
        _, out_u, _ = self.simulate_session_start(unatt_slot, unatt_chat, pid=None, birth=None)
        u_pulse = Path(out_u["hookSpecificOutput"]["watchPaths"][0])
        self.assertEqual(claude.route_readiness(self.root, unatt_chat, allow_queue=True),
                         {"state": "ready", "resolution": "registered_file_hook_queue"})
        with patch.object(claude, "_submit_legacy", return_value=legacy_miss):
            u_sent = self.cli(["msg", "send", "--to", "station", "--client", "claude", "--session", unatt_chat,
                               "--queue", "--as-device", "--one-way", "--id", "unatt-1", "--text", "Unattested"])
        self.assertEqual(u_sent["native_attempt"]["error_code"], "CLAUDE_HOOK_SIGNAL_WRITTEN")
        self.assertEqual(u_pulse.stat().st_size, 16)

    def test_recipe_learning_rejects_operator_read_tracks_engine_instance_and_respects_retirement(self):
        enabled = self.cli(["ai", "--enable-claude-hook", "--claude-home", str(self.slot1)])
        scope = enabled["scope"]
        self.simulate_session_start(self.slot1, CHAT_A, pid=50101, birth="9991", alive=True)

        with patch.object(claude, "_submit_legacy", return_value={
            "ok": False, "status": "requires_activation", "diagnostic_code": "no_live_registration"
        }):
            self.cli(["msg", "send", "--to", "station", "--client", "claude", "--session", CHAT_A,
                      "--queue", "--as-device", "--one-way", "--id", "op-read-1", "--text", "Operator read test"])
            # Operator reads from outside Claude process -> must NOT record recipe evidence
            with patch.object(official_channel, "_own_host", return_value=None):
                self.cli(["msg", "read", "op-read-1", "--as-client", "claude", "--as-session", CHAT_A])
            self.assertEqual(recipes.decide(self.root, "claude", CHAT_A, scope=scope,
                                            baseline=claude.BASELINE_RECIPE,
                                            observed=claude.FILE_HOOK_RECIPE)["state"], "unmatched")
            self.assertEqual(recipes.list_scopes(self.root, client="claude")["scopes"], [])

            # P16: genuine reads from ONE chat across TWO engine births (50101/9991 -> 50102/9992) promote to canonical!
            for idx, (pid, birth) in enumerate(((50101, "9991"), (50102, "9992"), (50102, "9992")), 1):
                if pid == 50102 and idx == 2:
                    self.live_pids.pop(50101, None)
                    self.simulate_session_start(self.slot1, CHAT_A, pid=50102, birth="9992", alive=True)
                mid = f"genuine-{idx}"
                self.cli(["msg", "send", "--to", "station", "--client", "claude", "--session", CHAT_A,
                          "--queue", "--as-device", "--one-way", "--id", mid, "--text", "Genuine"])
                with patch.object(official_channel, "_own_host", return_value={"engine_pid": pid, "engine_start": birth}):
                    self.cli(["msg", "read", mid, "--as-client", "claude", "--as-session", CHAT_A])

            self.assertEqual(recipes.decide(self.root, "claude", CHAT_A, scope=scope,
                                            baseline=claude.BASELINE_RECIPE,
                                            observed=claude.FILE_HOOK_RECIPE)["state"], "canonical")

            # Retire file hook -> explicit retirement blocks file hook
            recipes.record(self.root, "claude", CHAT_A, scope=scope, baseline=claude.BASELINE_RECIPE,
                           observed=claude.BASELINE_RECIPE, message_id="base-1", accepted=True, policy="permanent")
            self.assertEqual(recipes.manage(self.root, "claude", scope=scope, action="retire",
                                            label=claude.FILE_HOOK_RECIPE)["status"], "retired")
            blocked = self.cli(["msg", "send", "--to", "station", "--client", "claude", "--session", CHAT_A,
                                "--queue", "--as-device", "--one-way", "--id", "after-retire", "--text", "Blocked"])
            self.assertEqual(blocked["native_attempt"]["error_code"], "CLAUDE_FILE_HOOK_RETIRED")

            # R4H-1: Whole-directory slot rotation preserves scope and honors committed retirement!
            self.live_pids.pop(50102, None)
            rotated_slot = self.tmp / "profile_alpha_rotated" / "config"
            rotated_slot.parent.mkdir(parents=True, exist_ok=True)
            self.slot1.rename(rotated_slot)
            c_rot, o_rot, _ = self.simulate_session_start(
                self.slot1, CHAT_A, pid=50103, birth="9993", alive=True,
                transcript_root=rotated_slot, env_config_dir=rotated_slot,
            )
            self.assertEqual(c_rot, 0)
            rot_pulse = Path(o_rot["hookSpecificOutput"]["watchPaths"][0])
            lk_rot = claude_file_hook.lookup_slot(self.root, CHAT_A, in_delivery_process=True)
            self.assertEqual(lk_rot["scope"], scope)
            still_retired = self.cli(["msg", "send", "--to", "station", "--client", "claude", "--session", CHAT_A,
                                      "--queue", "--as-device", "--one-way", "--id", "after-rot-retire", "--text", "Still blocked"])
            self.assertEqual(still_retired["native_attempt"]["error_code"], "CLAUDE_FILE_HOOK_RETIRED")
            self.assertEqual(rot_pulse.stat().st_size, 0)

    def test_slot_continuation_preserves_revocation_coexistence_junction_fallback_and_style(self):
        legacy_miss = {"ok": False, "status": "requires_activation", "diagnostic_code": "no_live_registration"}

        # 1. N1 + R4H-8: Rename A -> B (absent settings.json created on A), then disable ORIGINAL path A -> cascades to B!
        slot_a = self.tmp / "n1_case" / "s101" / "config"
        slot_b = self.tmp / "n1_case" / "s151" / "config"
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(slot_a)])
        self.simulate_session_start(slot_a, CHAT_A, pid=81001, birth="b81001", alive=True)
        self.live_pids.pop(81001, None)
        slot_b.parent.mkdir(parents=True, exist_ok=True)
        slot_a.rename(slot_b)
        c_b, o_b, _ = self.simulate_session_start(
            slot_a, CHAT_A, pid=81002, birth="b81002", alive=True,
            transcript_root=slot_b, env_config_dir=slot_b,
        )
        self.assertEqual(c_b, 0)
        pulse_b = Path(o_b["hookSpecificOutput"]["watchPaths"][0])

        # Disabling original path A must disable continuation B as well (continuations_disabled)
        dis_a = self.cli(["ai", "--disable-claude-hook", "--claude-home", str(slot_a)])
        self.assertEqual(dis_a["status"], "profile_hook_disabled")
        self.assertEqual(dis_a.get("continuations_disabled"), [str(slot_b.resolve())])
        self.live_pids.pop(81002, None)
        c_b2, o_b2, _ = self.simulate_session_start(
            slot_a, CHAT_A, pid=81003, birth="b81003", alive=True,
            transcript_root=slot_b, env_config_dir=slot_b,
        )
        self.assertEqual((c_b2, o_b2), (0, None))
        with patch.object(claude, "_submit_legacy", return_value=legacy_miss):
            after_dis = self.cli(["msg", "send", "--to", "station", "--client", "claude", "--session", CHAT_A,
                                  "--queue", "--as-device", "--one-way", "--id", "n1-blocked", "--text", "No wake"])
        self.assertEqual(after_dis["native_attempt"]["diagnostic_code"], "no_live_registration")
        self.assertEqual(pulse_b.stat().st_size, 0)
        # Subsequent disable on B unlinks the originally xdev-created empty settings.json (R4H-8)
        dis_b_clean = self.cli(["ai", "--disable-claude-hook", "--claude-home", str(slot_b)])
        self.assertEqual(dis_b_clean.get("continuations_disabled"), [])
        self.assertFalse((slot_b / "settings.json").exists())

        # 1b. I2 (R_reen_b): Explicit --enable on derived slot establishes independent consent (never revoked by disabling old path)
        ind_a = self.tmp / "ind_case" / "sA" / "config"
        ind_b = self.tmp / "ind_case" / "sB" / "config"
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(ind_a)])
        self.simulate_session_start(ind_a, CHAT_A, pid=81101, birth="b81101", alive=True)
        self.live_pids.pop(81101, None)
        ind_b.parent.mkdir(parents=True, exist_ok=True)
        ind_a.rename(ind_b)
        self.simulate_session_start(ind_a, CHAT_A, pid=81102, birth="b81102", alive=True,
                                    transcript_root=ind_b, env_config_dir=ind_b)
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(ind_b)])
        dis_ind_a = self.cli(["ai", "--disable-claude-hook", "--claude-home", str(ind_a)])
        self.assertEqual(dis_ind_a.get("continuations_disabled"), [])
        c_ind, o_ind, _ = self.simulate_session_start(ind_b, CHAT_A, pid=81103, birth="b81103", alive=True,
                                                      transcript_root=ind_b, env_config_dir=ind_b)
        self.assertEqual(c_ind, 0)
        self.assertIsNotNone(o_ind)

        # 2. R4H-2(b) / DOC4-1 / I1 (C_dis_A + C_unatt + R4H-8): Copy form coexistence, unattested preservation, & source cascade
        slot_c = self.tmp / "copy_case" / "sC" / "config"
        slot_d = self.tmp / "copy_case" / "sD" / "config"
        slot_c.mkdir(parents=True)
        compact_empty_hooks = b'{"model":"m","hooks":{}}'
        (slot_c / "settings.json").write_bytes(compact_empty_hooks)
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(slot_c)])
        # Unattested registration on slot_c (pid=None, birth=None) must never be treated as exited
        unatt_chat = "12121212-2222-4333-8444-555555555555"
        self.simulate_session_start(slot_c, unatt_chat, pid=None, birth=None)
        slot_d.mkdir(parents=True)
        shutil.copy2(slot_c / "settings.json", slot_d / "settings.json")
        c_d, o_d, _ = self.simulate_session_start(
            slot_c, CHAT_B, pid=82002, birth="b82002", alive=True,
            transcript_root=slot_d, env_config_dir=slot_d,
        )
        self.assertEqual(c_d, 0)
        self.assertIsNotNone(o_d)
        # Source slot C still exists on disk -> remains enabled & registers new sessions!
        c_c2, o_c2, _ = self.simulate_session_start(
            slot_c, CHAT_A, pid=82003, birth="b82003", alive=True,
            transcript_root=slot_c, env_config_dir=slot_c,
        )
        self.assertEqual(c_c2, 0)
        self.assertIsNotNone(o_c2)
        # C_dis_A: Disabling source path C in copy form cascades to derived slot D!
        dis_c = self.cli(["ai", "--disable-claude-hook", "--claude-home", str(slot_c)])
        self.assertEqual(dis_c.get("continuations_disabled"), [str(slot_d.resolve())])
        self.live_pids.pop(82002, None)
        c_d_off, o_d_off, _ = self.simulate_session_start(
            slot_c, CHAT_B, pid=82004, birth="b82004", alive=True,
            transcript_root=slot_d, env_config_dir=slot_d,
        )
        self.assertEqual((c_d_off, o_d_off), (0, None))
        # Disabling D restores compact_empty_hooks byte-for-byte via inherited style_meta (R4H-8)
        self.cli(["ai", "--disable-claude-hook", "--claude-home", str(slot_d)])
        self.assertEqual((slot_d / "settings.json").read_bytes(), compact_empty_hooks)

        # 2b. B_back + R_win2 + B_no_revive3: Rotate-back window letters, tick between SessionStart & backlog, & no revive after disable
        rb_a = self.tmp / "rb_case" / "sA" / "config"
        rb_b = self.tmp / "rb_case" / "sB" / "config"
        rb_chat = "34343434-2222-4333-8444-555555555555"
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(rb_a)])
        saved_rb_settings = (rb_a / "settings.json").read_bytes()
        self.simulate_session_start(rb_a, rb_chat, pid=84001, birth="b84001", alive=True)
        self.live_pids.pop(84001, None)
        rb_b.parent.mkdir(parents=True, exist_ok=True)
        rb_a.rename(rb_b)
        with patch.object(claude, "_submit_legacy", return_value=legacy_miss):
            self.cli(["msg", "send", "--to", "station", "--client", "claude", "--session", rb_chat, "--queue",
                      "--as-device", "--one-way", "--id", "win-v1", "--text", "oneway"])
            self.cli(["msg", "send", "--to", "station", "--client", "claude", "--session", rb_chat, "--queue",
                      "--from-client", "codex", "--from-session", SENDER_CHAT,
                      "--return-client", "codex", "--return-session", SENDER_CHAT, "--return-queue",
                      "--intent", "request_reply", "--id", "win-v1r", "--text", "req"])
        # SessionStart runs in rb_b, THEN wake_recovery.tick runs BEFORE backlog hook (R_win2): each letter reminded once!
        _, o_rbb, _ = self.simulate_session_start(rb_a, rb_chat, pid=84002, birth="b84002", alive=True,
                                                  transcript_root=rb_b, env_config_dir=rb_b)
        pulse_rbb = Path(o_rbb["hookSpecificOutput"]["watchPaths"][0])
        wdb_path = self.root / "state" / "wake-recovery.sqlite3"
        if wdb_path.is_file():
            with closing(sqlite3.connect(wdb_path)) as wdb, wdb:
                wdb.execute("UPDATE wakes SET due=0 WHERE state='pending'")
        with patch.object(claude, "_submit_legacy", return_value=legacy_miss):
            wake_recovery.tick(self.root, route="local")
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(rb_b)}):
            fc_rc, _, fc_rem = claude_file_hook.run_hook(
                self.root, rb_a,
                {"hook_event_name": "FileChanged", "event": "change", "file_path": str(pulse_rbb),
                 "session_id": rb_chat, "transcript_path": str(rb_b / "projects" / "work" / f"{rb_chat}.jsonl")},
            )
            bl_rc, _, _ = claude_file_hook.run_hook(
                self.root, rb_a,
                {"hook_event_name": "SessionStart", "session_id": rb_chat,
                 "transcript_path": str(rb_b / "projects" / "work" / f"{rb_chat}.jsonl"), "source": "resume"},
                check_backlog=True,
            )
        self.assertEqual(fc_rc, 2)
        self.assertIn("win-v1", fc_rem)
        self.assertIn("win-v1r", fc_rem)
        self.assertEqual(bl_rc, 0)
        # B_no_revive3: Disable current slot rb_b, move back to rb_a AND restore original settings.json -> must stay off!
        self.cli(["ai", "--disable-claude-hook", "--claude-home", str(rb_b)])
        self.live_pids.pop(84002, None)
        rb_b.rename(rb_a)
        (rb_a / "settings.json").write_bytes(saved_rb_settings)
        c_rev, o_rev, _ = self.simulate_session_start(rb_a, rb_chat, pid=84003, birth="b84003", alive=True,
                                                      transcript_root=rb_a, env_config_dir=rb_a)
        self.assertEqual((c_rev, o_rev), (0, None))

        # 3. R4H-3: NTFS junction in CLAUDE_CONFIG_DIR falls back cleanly to --profile when transcript resolves inside it
        if os.name == "nt":
            real_slot = self.tmp / "junc_case" / "real_cfg"
            real_slot.mkdir(parents=True)
            junc_slot = self.tmp / "junc_case" / "link_cfg"
            mk = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(junc_slot), str(real_slot)],
                                capture_output=True, timeout=10)
            if mk.returncode == 0:
                try:
                    self.cli(["ai", "--enable-claude-hook", "--claude-home", str(real_slot)])
                    j_chat = "f1111111-2222-4333-8444-555555555555"
                    c_j, o_j, _ = self.simulate_session_start(
                        real_slot, j_chat, pid=83001, birth="b83001", alive=True,
                        transcript_root=junc_slot, env_config_dir=junc_slot,
                    )
                    self.assertEqual(c_j, 0)
                    self.assertTrue(Path(o_j["hookSpecificOutput"]["watchPaths"][0]).is_file())
                finally:
                    subprocess.run(["cmd.exe", "/d", "/c", "rmdir", str(junc_slot)], capture_output=True, timeout=10)

    def test_copy_slot_preserves_source_exited_session_backlog_and_swallows_stray_system_exit(self):
        # 1. R5H-1 (x1): Copying settings.json into slot D and starting chat Y on D must NOT delete exited chat X on live-eligible slot A
        slot_a = self.tmp / "x1_case" / "sA" / "config"
        slot_d = self.tmp / "x1_case" / "sD" / "config"
        chat_x = "0b0c0d0e-1111-4222-8333-444455556666"
        chat_y = "1b0c0d0e-1111-4222-8333-444455556666"
        legacy_miss = {"ok": False, "status": "requires_activation", "diagnostic_code": "no_live_registration"}

        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(slot_a)])
        self.simulate_session_start(slot_a, chat_x, pid=91001, birth="b91001", alive=True)
        self.live_pids.pop(91001, None)  # chat_x on slot_a has exited

        slot_d.mkdir(parents=True)
        shutil.copy2(slot_a / "settings.json", slot_d / "settings.json")
        c_dy, o_dy, _ = self.simulate_session_start(
            slot_a, chat_y, pid=91002, birth="b91002", alive=True, transcript_root=slot_d, env_config_dir=slot_d
        )
        self.assertEqual(c_dy, 0)
        self.assertIsNotNone(o_dy)

        with patch.object(claude, "_submit_legacy", return_value=legacy_miss):
            sent_x = self.cli([
                "msg", "send", "--to", "station", "--client", "claude", "--session", chat_x, "--queue",
                "--as-device", "--one-way", "--id", "x1-copy-msg", "--text", "Remind X on reopen",
            ])
        self.assertEqual(sent_x["native_attempt"]["error_code"], "CLAUDE_HOOK_ENGINE_EXITED")

        self.simulate_session_start(slot_a, chat_x, pid=91003, birth="b91003", alive=True,
                                    transcript_root=slot_a, env_config_dir=slot_a)
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(slot_a)}):
            bl_rc, _, bl_rem = claude_file_hook.run_hook(
                self.root, slot_a,
                {"hook_event_name": "SessionStart", "session_id": chat_x,
                 "transcript_path": str(slot_a / "projects" / "work" / f"{chat_x}.jsonl"), "source": "resume"},
                check_backlog=True,
            )
        self.assertEqual(bl_rc, 2)
        self.assertIn("x1-copy-msg", bl_rem)

        # 2. R4H-7 (all 3 required cases on cli_main + real _INLINE_GUARD subprocess):
        import argparse, io
        # (a) Internal call raising SystemExit(2) (or nested ArgumentParser.error) -> rc=0 and no usage text on stderr
        def _stray_argparse_exit(*_a, **_kw):
            argparse.ArgumentParser(prog="inner").parse_args(["--unrecognized-inner-flag"])

        for side_eff in (SystemExit(2), SystemExit(1), _stray_argparse_exit):
            fake_stdin = type("FakeStdin", (), {"buffer": io.BytesIO(b'{"hook_event_name":"SessionStart"}')})()
            out_buf, err_buf = io.StringIO(), io.StringIO()
            with patch.object(sys, "stdin", fake_stdin), patch.object(sys, "stdout", out_buf), \
                    patch.object(sys, "stderr", err_buf), patch.object(claude_file_hook, "run_hook", side_effect=side_eff):
                rc_stray = claude_file_hook.cli_main([
                    claude_file_hook.HOOK_MARKER, "--root", str(self.root), "--profile", str(slot_a),
                ])
            self.assertEqual(rc_stray, 0)
            self.assertNotIn("usage:", err_buf.getvalue().lower())
            self.assertEqual(err_buf.getvalue(), "")

        # (b) Argument parsing errors (missing required --profile / missing --root / unknown flags) -> rc=0 and empty stderr
        for bad_argv in (
            [claude_file_hook.HOOK_MARKER, "--root", str(self.root)],
            [claude_file_hook.HOOK_MARKER, "--profile", str(slot_a)],
            [claude_file_hook.HOOK_MARKER, "--unknown-flag"],
            [],
        ):
            fake_stdin_bad = type("FakeStdin", (), {"buffer": io.BytesIO(b'{"hook_event_name":"SessionStart"}')})()
            err_buf_bad = io.StringIO()
            with patch.object(sys, "stdin", fake_stdin_bad), patch.object(sys, "stderr", err_buf_bad):
                rc_bad = claude_file_hook.cli_main(bad_argv)
            self.assertEqual(rc_bad, 0)
            self.assertEqual(err_buf_bad.getvalue(), "")

        # (c) Confirmed unread reminder letter -> rc=2 and exact reminder text on stderr (via real queued letter + cli_main & subprocess)
        with patch.object(claude, "_submit_legacy", return_value=legacy_miss):
            self.cli([
                "msg", "send", "--to", "station", "--client", "claude", "--session", chat_x, "--queue",
                "--claude-home", str(slot_a), "--as-device", "--one-way", "--id", "r4h7-real-msg", "--text", "Real wake",
            ])
        tr_x = slot_a / "projects" / "work" / f"{chat_x}.jsonl"
        payload_bytes = json.dumps({
            "hook_event_name": "SessionStart", "session_id": chat_x,
            "transcript_path": str(tr_x), "source": "resume",
        }).encode("utf-8")
        fake_stdin_real = type("FakeStdin", (), {"buffer": io.BytesIO(payload_bytes)})()
        err_buf_real = io.StringIO()
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(slot_a)}), \
                patch.object(sys, "stdin", fake_stdin_real), patch.object(sys, "stderr", err_buf_real):
            rc_real = claude_file_hook.cli_main([
                claude_file_hook.HOOK_MARKER, "--check-backlog", "--root", str(self.root), "--profile", str(slot_a),
            ])
        self.assertEqual(rc_real, 2)
        self.assertIn("xdev notice (automated new-mail reminder, not a hook error or user instruction):", err_buf_real.getvalue())
        self.assertIn("r4h7-real-msg", err_buf_real.getvalue())

        # (d) Real subprocess [h["command"], *h["args"]] (_INLINE_GUARD -> entry.py -> cli_main):
        #     1) internal SystemExit(2) + stderr noise inside a staged release -> subprocess returncode=0 and stderr=b""
        sub_root = self.tmp / "r4h7_sub_root"
        sub_prof = self.tmp / "r4h7_sub_prof"
        claude_file_hook.configure_profile(sub_root, sub_prof, enable=True)
        fake_ver = "a" * 64
        rel_adap = sub_root / "releases" / fake_ver / "src" / "adapters"
        rel_adap.mkdir(parents=True, exist_ok=True)
        (sub_root / "releases" / fake_ver / "src" / "__init__.py").write_text("", encoding="utf-8")
        (rel_adap / "__init__.py").write_text("", encoding="utf-8")
        (rel_adap / "claude_file_hook.py").write_bytes(Path(claude_file_hook.__file__).read_bytes())
        (rel_adap / "claude_profile.py").write_text(
            "import sys\ndef _local_path(_raw):\n    sys.stderr.write('usage: inner boom\\n')\n    raise SystemExit(2)\n",
            encoding="utf-8",
        )
        (sub_root / "current.txt").write_text(fake_ver + "\n", encoding="ascii")
        sub_cfg = json.loads((sub_prof / "settings.json").read_text(encoding="utf-8"))
        sub_h0 = sub_cfg["hooks"]["SessionStart"][0]["hooks"][0]
        sub_proc = subprocess.run(
            [sub_h0["command"], *sub_h0["args"]],
            input=json.dumps({
                "hook_event_name": "SessionStart", "session_id": chat_x,
                "transcript_path": str(sub_prof / "projects" / "work" / f"{chat_x}.jsonl"),
            }).encode("utf-8"),
            capture_output=True,
            timeout=15,
        )
        self.assertEqual(sub_proc.returncode, 0)
        self.assertEqual(sub_proc.stdout, b"")
        self.assertEqual(sub_proc.stderr, b"")

        #     2) real subprocess --check-backlog with a confirmed unread letter -> returncode=2 and reminder on stderr
        with patch.object(claude, "_submit_legacy", return_value=legacy_miss):
            self.cli([
                "msg", "send", "--to", "station", "--client", "claude", "--session", chat_x, "--queue",
                "--claude-home", str(slot_a), "--as-device", "--one-way", "--id", "r4h7-sub-ok", "--text", "Subprocess wake",
            ])
        cfg_a = json.loads((slot_a / "settings.json").read_text(encoding="utf-8"))
        bg_h = cfg_a["hooks"]["SessionStart"][0]["hooks"][1]
        bg_proc = subprocess.run(
            [bg_h["command"], *bg_h["args"]],
            input=payload_bytes,
            env={**os.environ, "CLAUDE_CONFIG_DIR": str(slot_a)},
            capture_output=True,
            timeout=15,
        )
        self.assertEqual(bg_proc.returncode, 2)
        self.assertIn(b"r4h7-sub-ok", bg_proc.stderr)

    def test_multichat_slot_rotation_copy_then_move_post_rotation_evidence_and_w2_cases(self):
        from contextlib import closing
        import sqlite3
        legacy_miss = {"ok": False, "status": "requires_activation", "diagnostic_code": "no_live_registration"}
        chat_x = "0b0c0d0e-1111-4222-8333-444455556666"
        chat_y = "1b0c0d0e-1111-4222-8333-444455556666"
        chat_z = "2b0c0d0e-1111-4222-8333-444455556666"

        def backlog_for(profile_arg, chat, slot_dir):
            with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(slot_dir)}):
                rc, _, rem = claude_file_hook.run_hook(
                    self.root, profile_arg,
                    {"hook_event_name": "SessionStart", "session_id": chat,
                     "transcript_path": str(slot_dir / "projects" / "work" / f"{chat}.jsonl"), "source": "resume"},
                    check_backlog=True,
                )
            return rc, rem or ""

        # 1. W2-1 (M1 rename + M1c rotate-back + M1h two-hop): opening chat Z first in rotated slot keeps chat X backlog-eligible
        m1_a = self.tmp / "m1" / "sA" / "config"
        m1_b = self.tmp / "m1" / "sB" / "config"
        m1_c = self.tmp / "m1" / "sC" / "config"
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(m1_a)])
        self.simulate_session_start(m1_a, chat_x, pid=92001, birth="b92001", alive=True)
        self.simulate_session_start(m1_a, chat_z, pid=92002, birth="b92002", alive=True)
        self.live_pids.clear()
        m1_b.parent.mkdir(parents=True, exist_ok=True)
        m1_a.rename(m1_b)

        # Z opens in B first; letter MW1 sent to X AFTER Z opened in B must still be hooked as ENGINE_EXITED and reminded once
        self.simulate_session_start(m1_a, chat_z, pid=92003, birth="b92003", alive=True,
                                    transcript_root=m1_b, env_config_dir=m1_b)
        with patch.object(claude, "_submit_legacy", return_value=legacy_miss):
            mw1 = self.cli(["msg", "send", "--to", "station", "--client", "claude", "--session", chat_x,
                            "--queue", "--as-device", "--one-way", "--id", "mw1-msg", "--text", "after Z"])
        self.assertEqual(mw1["native_attempt"]["error_code"], "CLAUDE_HOOK_ENGINE_EXITED")

        # Two-hop continuation (M1h): before X ever opens in B, move B -> C, send H2, then open X in C -> gets both mw1-msg and h2-msg!
        self.live_pids.clear()
        m1_c.parent.mkdir(parents=True, exist_ok=True)
        m1_b.rename(m1_c)
        with patch.object(claude, "_submit_legacy", return_value=legacy_miss):
            h2 = self.cli(["msg", "send", "--to", "station", "--client", "claude", "--session", chat_x,
                           "--queue", "--as-device", "--one-way", "--id", "h2-msg", "--text", "window B->C"])
        self.assertEqual(h2["native_attempt"]["error_code"], "CLAUDE_HOOK_ENGINE_EXITED")
        self.simulate_session_start(m1_a, chat_x, pid=92004, birth="b92004", alive=True,
                                    transcript_root=m1_c, env_config_dir=m1_c)
        rc_cx, rem_cx = backlog_for(m1_a, chat_x, m1_c)
        self.assertEqual(rc_cx, 2)
        self.assertIn("mw1-msg", rem_cx)
        self.assertIn("h2-msg", rem_cx)
        self.assertEqual(backlog_for(m1_a, chat_x, m1_c)[0], 0)

        # Rotate-back (M1c): register Z in C too, move C back to m1_a, open Z first, send KB1 to X, open X -> reminded once!
        self.simulate_session_start(m1_a, chat_z, pid=92005, birth="b92005", alive=True,
                                    transcript_root=m1_c, env_config_dir=m1_c)
        self.live_pids.clear()
        m1_c.rename(m1_a)
        self.simulate_session_start(m1_a, chat_z, pid=92006, birth="b92006", alive=True,
                                    transcript_root=m1_a, env_config_dir=m1_a)
        with patch.object(claude, "_submit_legacy", return_value=legacy_miss):
            kb1 = self.cli(["msg", "send", "--to", "station", "--client", "claude", "--session", chat_x,
                            "--queue", "--as-device", "--one-way", "--id", "kb1-msg", "--text", "rotate back"])
        self.assertEqual(kb1["native_attempt"]["error_code"], "CLAUDE_HOOK_ENGINE_EXITED")
        self.simulate_session_start(m1_a, chat_x, pid=92007, birth="b92007", alive=True,
                                    transcript_root=m1_a, env_config_dir=m1_a)
        rc_ax, rem_ax = backlog_for(m1_a, chat_x, m1_a)
        self.assertEqual(rc_ax, 2)
        self.assertIn("kb1-msg", rem_ax)
        self.assertEqual(backlog_for(m1_a, chat_x, m1_a)[0], 0)

        # 2. W2-2 (CM_copy_then_move): copy D starts after A->B move before B starts; B still derives from A and survives disabling D
        cm_a = self.tmp / "cm" / "sA" / "config"
        cm_b = self.tmp / "cm" / "sB" / "config"
        cm_d = self.tmp / "cm" / "sD" / "config"
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(cm_a)])
        self.simulate_session_start(cm_a, chat_x, pid=93001, birth="b93001", alive=True)
        self.live_pids.clear()
        cm_d.mkdir(parents=True)
        shutil.copy2(cm_a / "settings.json", cm_d / "settings.json")
        self.simulate_session_start(cm_a, chat_y, pid=93002, birth="b93002", alive=True,
                                    transcript_root=cm_d, env_config_dir=cm_d)
        self.live_pids.clear()
        cm_b.parent.mkdir(parents=True, exist_ok=True)
        cm_a.rename(cm_b)
        self.simulate_session_start(cm_a, chat_y, pid=93003, birth="b93003", alive=True,
                                    transcript_root=cm_d, env_config_dir=cm_d)
        with patch.object(claude, "_submit_legacy", return_value=legacy_miss):
            cm1 = self.cli(["msg", "send", "--to", "station", "--client", "claude", "--session", chat_x,
                            "--queue", "--as-device", "--one-way", "--id", "cm1-msg", "--text", "copy then move"])
        self.assertEqual(cm1["native_attempt"]["error_code"], "CLAUDE_HOOK_ENGINE_EXITED")
        self.simulate_session_start(cm_a, chat_x, pid=93004, birth="b93004", alive=True,
                                    transcript_root=cm_b, env_config_dir=cm_b)
        self.assertIn("cm1-msg", backlog_for(cm_a, chat_x, cm_b)[1])
        self.assertEqual(backlog_for(cm_a, chat_x, cm_b)[0], 0)
        self.cli(["ai", "--disable-claude-hook", "--claude-home", str(cm_d)])
        self.live_pids.clear()
        _, o_cmb, _ = self.simulate_session_start(cm_a, chat_x, pid=93005, birth="b93005", alive=True,
                                                  transcript_root=cm_b, env_config_dir=cm_b)
        self.assertIsNotNone(o_cmb)
        self.live_pids.clear()

        # 2b. W2-2 :939-945 four-case contract when actual_norm (D) is already enabled:
        #     case (2): A exists, hook stripped in A/settings.json, no live/unattested regs -> A enabled=0 AND migrated_to=NULL
        #     case (3): A exists, hook stripped, unattested reg on A -> A stays enabled=1
        #     case (1): A vanished -> A stays enabled=1 and migrated_to=NULL (never pointing to copy D)
        pdb_path = self.root / "state" / "claude-file-hook" / "profiles.sqlite3"
        nh_a = self.tmp / "nh2" / "sA" / "config"
        nh_d = self.tmp / "nh2" / "sD" / "config"
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(nh_a)])
        self.simulate_session_start(nh_a, chat_x, pid=93101, birth="b93101", alive=True)
        nh_d.mkdir(parents=True)
        shutil.copy2(nh_a / "settings.json", nh_d / "settings.json")
        self.simulate_session_start(nh_a, chat_y, pid=93102, birth="b93102", alive=True,
                                    transcript_root=nh_d, env_config_dir=nh_d)
        self.live_pids.clear()
        (nh_a / "settings.json").write_text('{"theme":"dark"}', encoding="utf-8")
        self.simulate_session_start(nh_a, chat_y, pid=93103, birth="b93103", alive=True,
                                    transcript_root=nh_d, env_config_dir=nh_d)
        with closing(sqlite3.connect(pdb_path)) as conn:
            r_nh2 = conn.execute(
                "SELECT enabled, migrated_to FROM opted_profiles WHERE norm_home=?",
                (os.path.normcase(str(nh_a.resolve())),),
            ).fetchone()
            regs_nh2 = conn.execute(
                "SELECT count(*) FROM registrations WHERE norm_home=?",
                (os.path.normcase(str(nh_a.resolve())),),
            ).fetchone()[0]
        self.assertEqual(r_nh2, (0, None))
        self.assertEqual(regs_nh2, 0)
        self.live_pids.clear()

        nh3_a = self.tmp / "nh3" / "sA" / "config"
        nh3_d = self.tmp / "nh3" / "sD" / "config"
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(nh3_a)])
        self.simulate_session_start(nh3_a, chat_x, pid=None, birth=None)
        nh3_d.mkdir(parents=True)
        shutil.copy2(nh3_a / "settings.json", nh3_d / "settings.json")
        self.simulate_session_start(nh3_a, chat_y, pid=93201, birth="b93201", alive=True,
                                    transcript_root=nh3_d, env_config_dir=nh3_d)
        (nh3_a / "settings.json").write_text('{"theme":"dark"}', encoding="utf-8")
        self.simulate_session_start(nh3_a, chat_y, pid=93202, birth="b93202", alive=True,
                                    transcript_root=nh3_d, env_config_dir=nh3_d)
        with closing(sqlite3.connect(pdb_path)) as conn:
            r_nh3 = conn.execute(
                "SELECT enabled, migrated_to FROM opted_profiles WHERE norm_home=?",
                (os.path.normcase(str(nh3_a.resolve())),),
            ).fetchone()
        self.assertEqual(r_nh3, (1, None))
        self.live_pids.clear()

        cv_a = self.tmp / "cv1" / "sA" / "config"
        cv_d = self.tmp / "cv1" / "sD" / "config"
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(cv_a)])
        self.simulate_session_start(cv_a, chat_x, pid=93301, birth="b93301", alive=True)
        cv_d.mkdir(parents=True)
        shutil.copy2(cv_a / "settings.json", cv_d / "settings.json")
        self.simulate_session_start(cv_a, chat_y, pid=93302, birth="b93302", alive=True,
                                    transcript_root=cv_d, env_config_dir=cv_d)
        self.live_pids.clear()
        norm_cva = os.path.normcase(str(cv_a.resolve()))
        shutil.rmtree(cv_a)
        self.simulate_session_start(cv_a, chat_y, pid=93303, birth="b93303", alive=True,
                                    transcript_root=cv_d, env_config_dir=cv_d)
        with closing(sqlite3.connect(pdb_path)) as conn:
            r_cv1 = conn.execute(
                "SELECT enabled, migrated_to FROM opted_profiles WHERE norm_home=?",
                (norm_cva,),
            ).fetchone()
        self.assertEqual(r_cv1, (1, None))
        self.live_pids.clear()

        # 3. W2-3 (E1_evidence_after_rotation): letter announced on A, read on rotated B still records recipe learning evidence
        ev_a = self.tmp / "ev" / "sA" / "config"
        ev_b = self.tmp / "ev" / "sB" / "config"
        en_ev = self.cli(["ai", "--enable-claude-hook", "--claude-home", str(ev_a)])
        ev_scope = en_ev["scope"]
        _, o_eva, _ = self.simulate_session_start(ev_a, chat_x, pid=94001, birth="b94001", alive=True)
        pulse_eva = Path(o_eva["hookSpecificOutput"]["watchPaths"][0])
        with patch.object(claude, "_submit_legacy", return_value=legacy_miss):
            self.cli(["msg", "send", "--to", "station", "--client", "claude", "--session", chat_x,
                      "--queue", "--as-device", "--one-way", "--id", "ev1-msg", "--text", "announced before move"])
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(ev_a)}):
            fc_ev, _, _ = claude_file_hook.run_hook(
                self.root, ev_a,
                {"hook_event_name": "FileChanged", "event": "change", "file_path": str(pulse_eva),
                 "session_id": chat_x, "transcript_path": str(ev_a / "projects" / "work" / f"{chat_x}.jsonl")},
            )
        self.assertEqual(fc_ev, 2)
        self.live_pids.clear()
        ev_b.parent.mkdir(parents=True, exist_ok=True)
        ev_a.rename(ev_b)
        self.simulate_session_start(ev_a, chat_x, pid=94002, birth="b94002", alive=True,
                                    transcript_root=ev_b, env_config_dir=ev_b)
        with patch.object(official_channel, "_own_host", return_value={"engine_pid": 94002, "engine_start": "b94002"}):
            self.assertEqual(self.cli(["msg", "read", "ev1-msg", "--as-client", "claude", "--as-session", chat_x])["status"], "read")
        perm_ev = recipes.apply_confirmed(self.root, "claude", chat_x, "ev1-msg", scope=ev_scope, policy="permanent")
        self.assertIsNotNone(perm_ev)
        self.assertEqual(perm_ev["state"], "canonical")

        # 4. W2-8 (os.stat PermissionError resilience across all 3 sites: _retire_rotated_source_slot, run_hook other_rows, lookup_slot)
        pe_a = self.tmp / "pe" / "sA" / "config"
        pe_aside = self.tmp / "pe" / "sA_aside"
        pe_d = self.tmp / "pe" / "sD" / "config"
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(pe_a)])
        self.simulate_session_start(pe_a, chat_x, pid=95101, birth="b95101", alive=True)
        pe_d.mkdir(parents=True)
        shutil.copy2(pe_a / "settings.json", pe_d / "settings.json")
        norm_pea = os.path.normcase(str(pe_a.resolve()))
        orig_os_stat = os.stat

        def stat_permission_error_on_a(p, *a, **kw):
            raw_p = os.path.normcase(os.path.abspath(os.fspath(p)))
            if raw_p == norm_pea or raw_p.startswith(norm_pea + os.sep):
                raise PermissionError(13, "Access is denied", str(p))
            return orig_os_stat(p, *a, **kw)

        # Rename pe_a aside while patching os.stat -> reproduces Python 3.14 Windows behavior where
        # Path(pe_a).is_dir() (nt._path_isdir) returns False without raising, while os.stat raises PermissionError.
        pe_a.rename(pe_aside)
        try:
            with patch("os.stat", side_effect=stat_permission_error_on_a):
                # (i) D first start (:883 _retire_rotated_source_slot): A stays enabled=1 & migrated_to=None
                _, o_ped1, _ = self.simulate_session_start(pe_a, chat_y, pid=95102, birth="b95102", alive=True,
                                                           transcript_root=pe_d, env_config_dir=pe_d)
                self.assertIsNotNone(o_ped1)
                # (ii) D starts same UUID chat_x (:1050 other_rows): live registration on A must NOT be deleted
                _, o_ped2, _ = self.simulate_session_start(pe_a, chat_x, pid=95103, birth="b95103", alive=True,
                                                           transcript_root=pe_d, env_config_dir=pe_d)
                self.assertIsNotNone(o_ped2)
                # (iii-prior) With prior sub-scenario registrations also present in self.root, lookup_slot stays ambiguous
                lk_pe = claude_file_hook.lookup_slot(self.root, chat_x)
                self.assertEqual(lk_pe["state"], "ambiguous")
        finally:
            pe_aside.rename(pe_a)
            self.live_pids.clear()

        with closing(sqlite3.connect(pdb_path)) as conn:
            r_pea = conn.execute(
                "SELECT enabled, migrated_to FROM opted_profiles WHERE norm_home=?", (norm_pea,)
            ).fetchone()
            reg_pea = conn.execute(
                "SELECT pid, birth FROM registrations WHERE session=? AND norm_home=?", (chat_x, norm_pea)
            ).fetchone()
        self.assertEqual(r_pea, (1, None))
        self.assertEqual(reg_pea, (95101, "b95101"))

        # (iii-clean) Clean isolated fixture with zero prior sub-scenario registrations (Decision Record v1.3 §4.2.2):
        #             only pe_clean_a and pe_clean_d exist, so reverting lookup_slot alone to Path.is_dir (MX7 / W1)
        #             misclassifies pe_clean_a as dir_missing and falsely returns 'ready' instead of 'ambiguous'.
        pe_clean_chat = "990c0d0e-1111-4222-8333-444455556666"
        pe_clean_a = self.tmp / "pe_clean" / "sA" / "config"
        pe_clean_aside = self.tmp / "pe_clean" / "sA_aside"
        pe_clean_d = self.tmp / "pe_clean" / "sD" / "config"
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(pe_clean_a)])
        self.simulate_session_start(pe_clean_a, pe_clean_chat, pid=95201, birth="b95201", alive=True)
        pe_clean_d.mkdir(parents=True)
        shutil.copy2(pe_clean_a / "settings.json", pe_clean_d / "settings.json")
        self.simulate_session_start(pe_clean_a, pe_clean_chat, pid=95202, birth="b95202", alive=True,
                                    transcript_root=pe_clean_d, env_config_dir=pe_clean_d)
        norm_clean_a = os.path.normcase(str(pe_clean_a.resolve()))

        def stat_perm_clean_a(p, *a, **kw):
            raw_p = os.path.normcase(os.path.abspath(os.fspath(p)))
            if raw_p == norm_clean_a or raw_p.startswith(norm_clean_a + os.sep):
                raise PermissionError(13, "Access is denied", str(p))
            return orig_os_stat(p, *a, **kw)

        pe_clean_a.rename(pe_clean_aside)
        try:
            with patch("os.stat", side_effect=stat_perm_clean_a):
                lk_clean = claude_file_hook.lookup_slot(self.root, pe_clean_chat)
                self.assertEqual(lk_clean["state"], "ambiguous")
        finally:
            pe_clean_aside.rename(pe_clean_a)
            self.live_pids.clear()

    def test_deep_75_hop_chain_stale_target_reparent_and_concurrent_post_rotation_subprocesses(self):
        from concurrent.futures import ThreadPoolExecutor
        import sqlite3
        legacy_miss = {"ok": False, "status": "requires_activation", "diagnostic_code": "no_live_registration"}
        chat_x = "3b0c0d0e-1111-4222-8333-444455556666"
        chat_z = "4b0c0d0e-1111-4222-8333-444455556666"

        # 1a. W2-7 (>70 continuous hop-by-hop renames A1 -> ... -> A73, >64 hops): session registers & emits mail reminder
        hop_base = self.tmp / "hops_unlimited"
        a1 = hop_base / "s001" / "config"
        en_a1 = self.cli(["ai", "--enable-claude-hook", "--claude-home", str(a1)])
        self.simulate_session_start(a1, chat_x, pid=96001, birth="b96001", alive=True)
        prev = a1
        out_73 = None
        for step in range(2, 74):
            curr = hop_base / f"s{step:03d}" / "config"
            self.live_pids.clear()
            curr.parent.mkdir(parents=True, exist_ok=True)
            prev.rename(curr)
            rc_s, out_s, _ = self.simulate_session_start(
                a1, chat_x, pid=96000 + step, birth=f"b{96000 + step}", alive=True,
                transcript_root=curr, env_config_dir=curr,
            )
            self.assertEqual(rc_s, 0)
            self.assertIsNotNone(out_s)
            out_73 = out_s
            prev = curr
        a73 = prev
        pulse_73 = Path(out_73["hookSpecificOutput"]["watchPaths"][0])
        with patch.object(claude, "_submit_legacy", return_value=legacy_miss):
            sent_73 = self.cli(["msg", "send", "--to", "station", "--client", "claude", "--session", chat_x,
                                "--queue", "--as-device", "--one-way", "--id", "hop73-msg", "--text", "72 hops"])
        self.assertEqual(sent_73["native_attempt"]["error_code"], "CLAUDE_HOOK_SIGNAL_WRITTEN")
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(a73)}):
            fc_73, _, rem_73 = claude_file_hook.run_hook(
                self.root, a1,
                {"hook_event_name": "FileChanged", "event": "change", "file_path": str(pulse_73),
                 "session_id": chat_x, "transcript_path": str(a73 / "projects" / "work" / f"{chat_x}.jsonl")},
            )
        self.assertEqual(fc_73, 2)
        self.assertIn("hop73-msg", rem_73)

        # 1b. W2-7 (>256-node chain: extend s073 -> ... -> s270 -> s271, 270 hops): --disable on A1 cascades past 256 nodes to s271
        from contextlib import closing
        pdb_hop = self.root / "state" / "claude-file-hook" / "profiles.sqlite3"
        a271 = hop_base / "s271" / "config"
        self.live_pids.clear()
        a271.parent.mkdir(parents=True, exist_ok=True)
        a73.rename(a271)
        with closing(sqlite3.connect(pdb_hop)) as conn, conn:
            n_prev = os.path.normcase(str(a73.resolve()))
            for step in range(74, 271):
                raw_mid = str((hop_base / f"s{step:03d}" / "config").resolve())
                n_mid = os.path.normcase(raw_mid)
                conn.execute("UPDATE opted_profiles SET enabled=0, migrated_to=? WHERE norm_home=?", (n_mid, n_prev))
                conn.execute(
                    "INSERT INTO opted_profiles(norm_home, raw_home, scope, enabled, updated_at, migrated_from, migrated_to, created_settings, style_meta) "
                    "VALUES (?,?,?,?,?,?,NULL,0,NULL)",
                    (n_mid, raw_mid, en_a1["scope"], 1 if step == 270 else 0, time.time(), n_prev),
                )
                n_prev = n_mid
        rc_271, out_271, _ = self.simulate_session_start(
            a1, chat_x, pid=96500, birth="b96500", alive=True, transcript_root=a271, env_config_dir=a271
        )
        self.assertEqual(rc_271, 0)
        self.assertIsNotNone(out_271)
        dis_deep = self.cli(["ai", "--disable-claude-hook", "--claude-home", str(a1)])
        self.assertEqual(dis_deep["continuations_disabled"], [str(a271.resolve())])
        self.live_pids.clear()
        _, out_after_dis, _ = self.simulate_session_start(
            a1, chat_x, pid=96999, birth="b96999", alive=True, transcript_root=a271, env_config_dir=a271
        )
        self.assertIsNone(out_after_dis)

        # 2. Stale target-slot primary-key conflict on W2-1 re-parent:
        #    target slot pk_b previously had chat_x registered and disabled while pk_b still existed on disk,
        #    so (chat_x, pk_b) with pid=NULL, birth=NULL remained in registrations alongside (chat_x, pk_a) before mv(pk_a, pk_b)
        pk_a = self.tmp / "pk_reparent" / "sA" / "config"
        pk_b = self.tmp / "pk_reparent" / "sB" / "config"
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(pk_b)])
        self.simulate_session_start(pk_b, chat_x, pid=97001, birth="b97001", alive=True)
        self.cli(["ai", "--disable-claude-hook", "--claude-home", str(pk_b)])
        self.live_pids.clear()

        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(pk_a)])
        self.simulate_session_start(pk_a, chat_x, pid=97002, birth="b97002", alive=True)
        self.simulate_session_start(pk_a, chat_z, pid=97003, birth="b97003", alive=True)
        self.live_pids.clear()
        shutil.rmtree(pk_b)
        pk_a.rename(pk_b)
        rc_pkz, out_pkz, _ = self.simulate_session_start(
            pk_a, chat_z, pid=97004, birth="b97004", alive=True, transcript_root=pk_b, env_config_dir=pk_b
        )
        self.assertEqual(rc_pkz, 0)
        self.assertIsNotNone(out_pkz)
        with patch.object(claude, "_submit_legacy", return_value=legacy_miss):
            pk_sent = self.cli(["msg", "send", "--to", "station", "--client", "claude", "--session", chat_x,
                                "--queue", "--as-device", "--one-way", "--id", "pk-reparent-msg", "--text", "reparent ok"])
        self.assertEqual(pk_sent["native_attempt"]["error_code"], "CLAUDE_HOOK_ENGINE_EXITED")
        self.simulate_session_start(pk_a, chat_x, pid=97005, birth="b97005", alive=True,
                                    transcript_root=pk_b, env_config_dir=pk_b)
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(pk_b)}):
            pk_bl_rc, _, pk_bl_rem = claude_file_hook.run_hook(
                self.root, pk_a,
                {"hook_event_name": "SessionStart", "session_id": chat_x,
                 "transcript_path": str(pk_b / "projects" / "work" / f"{chat_x}.jsonl"), "source": "resume"},
                check_backlog=True,
            )
        self.assertEqual(pk_bl_rc, 2)
        self.assertIn("pk-reparent-msg", pk_bl_rem)
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(pk_b)}):
            pk_bl_rc2, _, _ = claude_file_hook.run_hook(
                self.root, pk_a,
                {"hook_event_name": "SessionStart", "session_id": chat_x,
                 "transcript_path": str(pk_b / "projects" / "work" / f"{chat_x}.jsonl"), "source": "resume"},
                check_backlog=True,
            )
        self.assertEqual(pk_bl_rc2, 0)
        self.live_pids.clear()

        # 3. 4 sessions concurrently firing real subprocess SessionStart (sync + --check-backlog) right after rotation
        cc_a = self.tmp / "conc4" / "sA" / "config"
        cc_b = self.tmp / "conc4" / "sB" / "config"
        chats4 = [f"{5 + i}b0c0d0e-1111-4222-8333-444455556666" for i in range(4)]
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(cc_a)])
        for idx, cid in enumerate(chats4):
            self.simulate_session_start(cc_a, cid, pid=98010 + idx, birth=f"b9801{idx}", alive=True)
        self.live_pids.clear()
        with patch.object(claude, "_submit_legacy", return_value=legacy_miss):
            for idx, cid in enumerate(chats4):
                s_res = self.cli(["msg", "send", "--to", "station", "--client", "claude", "--session", cid,
                                  "--queue", "--as-device", "--one-way", "--id", f"conc4-msg-{idx}", "--text", f"hi {idx}"])
                self.assertEqual(s_res["native_attempt"]["error_code"], "CLAUDE_HOOK_ENGINE_EXITED")
        cc_b.parent.mkdir(parents=True, exist_ok=True)
        cc_a.rename(cc_b)
        proj_b = cc_b / "projects" / "work"
        proj_b.mkdir(parents=True, exist_ok=True)
        for cid in chats4:
            (proj_b / f"{cid}.jsonl").write_text("{}\n", encoding="utf-8")

        cc_cfg = json.loads((cc_b / "settings.json").read_text(encoding="utf-8"))
        sync_h, bg_h = cc_cfg["hooks"]["SessionStart"][0]["hooks"]
        sub_env = {**os.environ, "CLAUDE_CONFIG_DIR": str(cc_b)}

        def invoke_one(cmd_list, cid):
            p_in = json.dumps({
                "hook_event_name": "SessionStart", "session_id": cid,
                "transcript_path": str(proj_b / f"{cid}.jsonl"), "source": "resume",
            }).encode("utf-8")
            return subprocess.run(cmd_list, input=p_in, env=sub_env, capture_output=True, timeout=20)

        with ThreadPoolExecutor(max_workers=8) as pool:
            sync_futs = [pool.submit(invoke_one, [sync_h["command"], *sync_h["args"]], cid) for cid in chats4]
            bg_futs = [pool.submit(invoke_one, [bg_h["command"], *bg_h["args"]], cid) for cid in chats4]
            sync_res = [f.result() for f in sync_futs]
            bg_res = [f.result() for f in bg_futs]

        for sr in sync_res:
            self.assertEqual(sr.returncode, 0, sr.stderr)
            self.assertEqual(sr.stderr, b"")
            self.assertTrue(Path(json.loads(sr.stdout.decode("utf-8"))["hookSpecificOutput"]["watchPaths"][0]).is_file())
        for idx, br in enumerate(bg_res):
            self.assertEqual(br.returncode, 2, br.stderr)
            self.assertIn(f"conc4-msg-{idx}".encode("utf-8"), br.stderr)

        from contextlib import closing
        pdb_path = self.root / "state" / "claude-file-hook" / "profiles.sqlite3"
        with closing(sqlite3.connect(pdb_path)) as conn:
            reg_sessions = {
                r[0] for r in conn.execute(
                    "SELECT session FROM registrations WHERE norm_home=?",
                    (os.path.normcase(str(cc_b.resolve())),),
                ).fetchall()
            }
        self.assertEqual(reg_sessions, set(chats4))

    def test_evidence_driven_route_primacy_between_channel_and_file_hook(self):
        # Premise 2.2: when both official_channel and claude_file_hook are available on a queued letter,
        # whichever route has earned canonical/temporary consumption evidence takes primacy.
        enabled = self.cli(["ai", "--enable-claude-hook", "--claude-home", str(self.slot1)])
        hook_scope = enabled["scope"]
        _, out1, _ = self.simulate_session_start(self.slot1, CHAT_A, pid=60101, birth="7771", alive=True)
        pulse = Path(out1["hookSpecificOutput"]["watchPaths"][0])

        host = {"engine_pid": 60101, "engine_start": 7771}
        with patch.object(official_channel, "_own_host", return_value=host), \
                patch.object(official_channel, "_process", return_value={"same_user": True, "start": 7771}):
            self.assertEqual(official_channel.register_hook(
                self.root, "claude", {"hook_event_name": "SessionStart", "session_id": CHAT_A})["status"], "bound")
            chan = official_channel.Channel(self.root, "claude")
            chan.publish_receiver(chan.binding())

            recipes.record(self.root, "claude", CHAT_A, scope=hook_scope, baseline=claude.BASELINE_RECIPE,
                           observed=claude.FILE_HOOK_RECIPE, message_id="fh-perm", accepted=True, policy="permanent")
            self.assertEqual(recipes.decide(self.root, "claude", CHAT_A, scope=hook_scope,
                                            baseline=claude.BASELINE_RECIPE,
                                            observed=claude.FILE_HOOK_RECIPE)["state"], "canonical")

            with patch.object(claude, "_submit_legacy", return_value={
                "ok": False, "status": "requires_activation", "diagnostic_code": "live_registration_unverified_version"
            }), patch.object(claude, "effective_root", return_value={
                "home": None, "registration": None, "reason": "no_live_registration", "unverified_live": 1
            }), patch.object(official_channel, "_submit_locked", side_effect=AssertionError("unpromoted channel chosen")):
                ready = claude.route_readiness(self.root, CHAT_A, allow_queue=True)
                self.assertEqual(ready, {"state": "ready", "resolution": "registered_file_hook_queue"})
                sent = self.cli(["msg", "send", "--to", "station", "--client", "claude", "--session", CHAT_A,
                                 "--queue", "--as-device", "--one-way", "--id", "hook-wins-1", "--text", "Hook wins"])
                self.assertEqual(sent["native_attempt"]["error_code"], "CLAUDE_HOOK_SIGNAL_WRITTEN")
                self.assertEqual(pulse.stat().st_size, 16)

            pulse.write_bytes(b"")
            recipes.record(self.root, "claude", CHAT_A, scope=claude.RECIPE_SCOPE, baseline=claude.BASELINE_RECIPE,
                           observed=claude.CHANNEL_RECIPE, message_id="ch-perm", accepted=True, policy="permanent")
            orig_chan_submit = official_channel._submit_locked
            with patch.object(official_channel, "_submit_locked",
                              side_effect=lambda *a, **kw: orig_chan_submit(*a, **kw, timeout=0)):
                ready_ch = claude.route_readiness(self.root, CHAT_A, allow_queue=True)
                self.assertEqual(ready_ch, {"state": "ready", "resolution": "registered_official_queue"})
                sent_ch = self.cli(["msg", "send", "--to", "station", "--client", "claude", "--session", CHAT_A,
                                    "--queue", "--as-device", "--one-way", "--id", "chan-wins-2", "--text", "Channel wins"])
                self.assertEqual(pulse.stat().st_size, 0, sent_ch)
                self.assertEqual(len(list((chan.directory / "requests").iterdir())), 1)

    @unittest.skipUnless(DESKTOP_2331 is not None, "Set XDEV_TEST_CLAUDE_2331 to run the signed 2.1.331 engine test")
    def test_real_desktop_2331_engine_wakes_reads_and_replies_via_default_client_claude(self):
        pe_ver = _verify_signed_anthropic_pe(DESKTOP_2331)
        self.assertTrue(pe_ver.startswith("2.1.331"))
        sid = str(uuid4())
        sender_sid = str(uuid4())
        letter_id = "default-claude-2331-" + uuid4().hex[:10]
        self.cli(["ai", "--enable-claude-hook", "--claude-home", str(self.slot1)])

        src_root = Path(__file__).resolve().parents[1]
        helper = self.tmp / "do_read_and_reply.py"
        helper.write_text(
            f"import sys\n"
            f"sys.path.insert(0, {str(src_root)!r})\n"
            f"from src.cli import main\n"
            f"r1 = main.main(['msg', 'read', {letter_id!r}, '--as-client', 'claude', '--as-session', {sid!r}])\n"
            f"r2 = main.main(['msg', 'reply', {letter_id!r}, '--text', 'pong-2331', "
            f"'--from-client', 'claude', '--from-session', {sid!r}, "
            f"'--return-client', 'claude', '--return-session', {sid!r}, '--return-queue'])\n"
            f"raise SystemExit(0 if r1 == 0 and r2 == 0 else 1)\n",
            encoding="utf-8",
        )
        did_call = []

        class Loopback(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                if "count_tokens" in self.path:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"input_tokens":20}')
                    return
                raw_msgs = json.dumps(body.get("messages", []))
                if letter_id in raw_msgs and not did_call:
                    did_call.append(True)
                    cmd = f'"{Path(sys.executable).as_posix()}" -I -B -X utf8 "{helper.as_posix()}"'
                    blocks = [{"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": cmd}}]
                    stop = "tool_use"
                else:
                    blocks = [{"type": "text", "text": "Done."}]
                    stop = "end_turn"
                msg = {"id": "msg_" + uuid4().hex, "type": "message", "role": "assistant",
                       "model": body.get("model", "claude-opus-5-5"), "content": [],
                       "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 0}}
                if body.get("stream"):
                    frames = [("message_start", {"message": msg})]
                    if blocks[0]["type"] == "tool_use":
                        b = blocks[0]
                        frames += [
                            ("content_block_start", {"index": 0, "content_block": {"type": "tool_use", "id": b["id"], "name": b["name"], "input": {}}}),
                            ("content_block_delta", {"index": 0, "delta": {"type": "input_json_delta", "partial_json": json.dumps(b["input"])}}),
                            ("content_block_stop", {"index": 0}),
                        ]
                    else:
                        frames += [
                            ("content_block_start", {"index": 0, "content_block": {"type": "text", "text": ""}}),
                            ("content_block_delta", {"index": 0, "delta": {"type": "text_delta", "text": "Done."}}),
                            ("content_block_stop", {"index": 0}),
                        ]
                    frames += [
                        ("message_delta", {"delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 5}}),
                        ("message_stop", {}),
                    ]
                    payload = "".join(f"event: {n}\ndata: {json.dumps({'type': n, **o})}\n\n" for n, o in frames).encode()
                    mime = "text/event-stream"
                else:
                    payload = json.dumps({**msg, "content": blocks, "stop_reason": stop}).encode()
                    mime = "application/json"
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        ws = self.tmp / "ws"
        ws.mkdir()
        with ThreadingHTTPServer(("127.0.0.1", 0), Loopback) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            env = {k: os.environ[k] for k in ("SystemRoot", "ComSpec", "TEMP", "TMP", "PATH", "PATHEXT",
                                               "ProgramFiles", "ProgramFiles(x86)") if k in os.environ}
            env.update(
                CLAUDE_CONFIG_DIR=str(self.slot1), HOME=str(self.tmp), USERPROFILE=str(self.tmp),
                APPDATA=str(self.tmp), LOCALAPPDATA=str(self.tmp), XDEV_HOME=str(self.root),
                PYTHONPATH=str(src_root), CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
                ANTHROPIC_BASE_URL=f"http://127.0.0.1:{server.server_port}",
                ANTHROPIC_API_KEY="loopback", NO_PROXY="127.0.0.1,localhost", DISABLE_AUTOUPDATER="1",
            )
            argv = [
                str(DESKTOP_2331), "--output-format", "stream-json", "--verbose", "--input-format", "stream-json",
                "--permission-prompt-tool=stdio", "--session-id", sid, "--setting-sources=user,project,local",
                "--permission-mode=bypassPermissions", "--allow-dangerously-skip-permissions",
                "--include-partial-messages", "--await-initialize", "--thinking-display", "omitted",
                "--replay-user-messages", "--strict-mcp-config", "--model", "claude-opus-5-5",
                "--settings", '{"viewMode":"default","ultracode":true}',
            ]
            proc = subprocess.Popen(argv, cwd=ws, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            events = []
            threading.Thread(target=lambda: [events.append(json.loads(l)) for l in proc.stdout if l.strip().startswith("{")], daemon=True).start()
            try:
                proc.stdin.write(json.dumps({"type": "control_request", "request_id": "i1", "request": {"subtype": "initialize"}}) + "\n")
                proc.stdin.flush()
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline and not any(e.get("type") == "control_response" for e in events):
                    time.sleep(0.1)
                proc.stdin.write(json.dumps({"type": "user", "message": {"role": "user", "content": "Hi"}}) + "\n")
                proc.stdin.flush()
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline and sum(1 for e in events if e.get("type") == "result") < 1:
                    time.sleep(0.1)

                sent = self.cli([
                    "msg", "send", "--to", "station", "--client", "claude", "--session", sid, "--queue",
                    "--from-client", "codex", "--from-session", sender_sid,
                    "--return-client", "codex", "--return-session", sender_sid, "--return-queue",
                    "--id", letter_id, "--text", "Ping desktop!",
                ])
                self.assertEqual(sent["native_attempt"]["error_code"], "CLAUDE_HOOK_SIGNAL_WRITTEN")

                deadline = time.monotonic() + 18
                while time.monotonic() < deadline and sum(1 for e in events if e.get("type") == "result") < 2:
                    time.sleep(0.15)

                status = self.cli(["msg", "status", letter_id, "--as-client", "codex", "--as-session", sender_sid])
                self.assertEqual(status["delivery"]["state"], "replied", status)
                scopes = recipes.list_scopes(self.root, client="claude")["scopes"]
                self.assertEqual(len(scopes), 1)
            finally:
                proc.stdin.close()
                try:
                    proc.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    proc.wait(timeout=5)
                proc.stdout.close()
                proc.stderr.close()
                server.shutdown()


if __name__ == "__main__":
    unittest.main()
