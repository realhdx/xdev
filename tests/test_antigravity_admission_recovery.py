"""Exercise the production mailbox, sidecar RPC and admission ledgers with an isolated host."""
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from src.adapters import antigravity as ag
from src.runtime import messages, session_relay, wake_recovery as wake


CHAT = "00000000-0000-4000-8000-000000000001"
OTHER = "00000000-0000-4000-8000-000000000002"


class AdmissionRecovery(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "config.json").write_text(json.dumps({"device": "station", "peers": {"peer": {"ssh": "test"}}}))
        self.directory = self.root / "state/antigravity-native"
        self.directory.mkdir(parents=True)
        self.now = time.time()
        self.enterContext(patch.object(wake, "_now", side_effect=lambda: self.now))
        self.writes = []
        self.metadata_ready = True
        self.drop_response = False
        self.projects = ()
        self.project = "test-project"
        self.key = secrets.token_hex(32)
        self.enterContext(patch.object(ag, "_native", side_effect=self.host))
        self.enterContext(patch.object(ag, "_observe_submission", side_effect=self.observe))
        case = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                if self.path != "/rpc" or self.headers.get("X-Xdev-Auth") != case.key:
                    self.send_error(403)
                    return
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                result = ag._handle(case.directory, "fixture-agentapi", case.sessions, payload, projects=case.projects)
                if payload["op"] == "notify" and case.drop_response:
                    self.close_connection = True
                    return
                body = json.dumps({"schema": ag.SCHEMA, **result}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(self.server.shutdown)
        self.bind([CHAT])

    def bind(self, sessions, **fields):
        self.sessions = sessions
        value = {"schema": ag.SCHEMA, "pid": os.getpid(), "process_start": ag._start_token(),
                 "port": self.server.server_port, "token": self.key, "sessions": sessions, **fields}
        (self.directory / "binding.json").write_text(json.dumps(value), encoding="utf-8")

    def host(self, executable, op, *args, **kwargs):
        if op == "get-conversation-metadata":
            if not self.metadata_ready:
                raise TimeoutError("isolated read timeout")
            return {"response": {"conversationMetadata": {"metadata": {"rootConversationId": args[0],
                    "parentConversationId": "", "nestingDepth": 0, "projectId": self.project}}}}
        self.assertEqual(op, "send-message")
        self.writes.append((args[1], args[2]))
        return {"response": {}}

    def observe(self, root, session, notice):
        self.assertIn((session, notice), self.writes)
        return {"kind": "native_original_session_notice"}, ag.TRACE_IMMEDIATE

    def initial(self, identifier, intent="request_reply"):
        target = {"device": "station", "client": "antigravity", "session": CHAT}
        envelope = {"id": identifier, "from": "peer", "to": "station", "text": "test",
                    "subject": "fixture", "kind": "message", "envelope_version": 2,
                    "sender_endpoint": {"device": "peer", "client": "dsh", "session": "session-" + OTHER},
                    "recipient_identity": target, "recipient_endpoint": {**target, "delivery": "queue"},
                    "communication_intent": intent}
        messages.handle(self.root, "deliver", envelope)
        notice = {"id": identifier, "client": "antigravity", "session": CHAT}
        result = session_relay.notify_local(self.root, notice)
        recovery = wake.remember(self.root, notice, result, route="local")
        return result, recovery, notice

    def recover(self, notice):
        return wake.recover(self.root, notice["id"], route="local")

    def test_stale_binding_and_disconnected_bridge_recover_once_under_contention(self):
        # Preserve the installed binding while the loopback port has no listener.
        with socket.socket() as offline:
            offline.bind(("127.0.0.1", 0))
            self.bind([CHAT], port=offline.getsockname()[1])
            rejected, recovery, notice = self.initial("disconnected")
        self.assertEqual(rejected["status"], "requires_activation")
        self.assertIs(rejected["send_attempted"], False)
        self.assertTrue(recovery["scheduled"])
        self.assertFalse(self.writes)
        self.bind([CHAT])
        with ThreadPoolExecutor(max_workers=4) as workers:
            list(workers.map(lambda _: self.recover(notice), range(6)))
        self.assertEqual(self.recover(notice)["status"], "wake_accepted")
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.writes[0][0], CHAT)
        self.assertIn("disconnected", self.writes[0][1])

    def test_scope_is_not_extended_until_binding_explicitly_changes(self):
        self.bind([OTHER])
        document = self.directory / "binding.json"
        original = document.read_bytes()
        rejected, recovery, notice = self.initial("scope")
        self.assertIs(rejected["send_attempted"], False)
        self.assertEqual(rejected["recipe_feedback"]["reason"], "profile_unverified")
        self.assertTrue(recovery["scheduled"])
        self.assertTrue(self.recover(notice)["scheduled"])
        self.assertEqual(original, document.read_bytes())
        self.assertFalse(self.writes)
        self.bind([CHAT])
        self.now += 60
        self.assertEqual(self.recover(notice)["status"], "wake_accepted")
        self.assertEqual(len(self.writes), 1)

    @unittest.skipUnless(os.name == "nt", "Windows pins the sidecar process creation time")
    def test_stale_pid_start_and_transient_process_query_are_prewrite(self):
        self.bind([CHAT], process_start="0")
        stale, recovery, original = self.initial("stale-process")
        self.assertIs(stale["send_attempted"], False)
        self.assertTrue(recovery["scheduled"])
        self.bind([CHAT])
        with patch("src.adapters.claude._process", side_effect=OSError("test process lookup")):
            transient, recovery, other = self.initial("unverified-process")
        self.assertIs(transient["send_attempted"], False)
        self.assertTrue(recovery["scheduled"])
        self.assertFalse(self.writes)
        for notice in (original, other):
            self.assertEqual(self.recover(notice)["status"], "wake_accepted")
        self.assertEqual(len(self.writes), 2)

    def test_unreadable_binding_and_readonly_metadata_failure_can_recover(self):
        (self.directory / "binding.json").write_bytes(b"{")
        result, recovery, damaged = self.initial("reloading")
        self.assertIs(result["send_attempted"], False)
        self.assertTrue(recovery["scheduled"])
        self.bind([CHAT])
        self.assertEqual(self.recover(damaged)["status"], "wake_accepted")
        self.metadata_ready = False
        result, recovery, notice = self.initial("metadata")
        self.assertIs(result["native_write_attempted"], False)
        self.assertTrue(recovery["scheduled"])
        self.assertEqual(len(self.writes), 1)
        self.metadata_ready = True
        self.assertEqual(self.recover(notice)["status"], "wake_accepted")
        self.assertEqual(len(self.writes), 2)

    def test_project_denial_preserves_exact_grant_until_explicit_reauthorization(self):
        self.bind([], scope="verified_project_roots")
        self.projects = {"other-project"}
        result, recovery, notice = self.initial("project")
        self.assertEqual(result["status"], "requires_receiver_binding")
        self.assertIs(result["native_write_attempted"], False)
        self.assertTrue(recovery["scheduled"])
        self.assertTrue(self.recover(notice)["scheduled"])
        self.assertFalse(self.writes)
        self.projects = {self.project}
        self.now += 60
        self.assertEqual(self.recover(notice)["status"], "wake_accepted")

    def test_lost_response_after_native_write_blocks_both_resend_paths(self):
        self.drop_response = True
        result, recovery, notice = self.initial("ambiguous")
        self.assertEqual(result["status"], "unknown")
        self.assertFalse(recovery["scheduled"])
        self.assertEqual(len(self.writes), 1)
        self.drop_response = False
        self.assertTrue(session_relay.notify_local(self.root, notice)["repeat_suppressed"])
        self.assertEqual(self.recover(notice)["status"], "suppressed")
        self.assertEqual(len(self.writes), 1)

    def test_expired_letters_and_inform_intent_never_receive_recovery(self):
        self.bind([OTHER])
        _, _, notice = self.initial("expiry")
        _, info, _ = self.initial("one-way", intent="inform")
        self.assertEqual(info["status"], "no_recovery_requested")
        self.now += wake.WINDOW + 60
        self.bind([CHAT])
        self.assertEqual(self.recover(notice)["status"], "expired")
        self.assertFalse(self.writes)

    def test_readonly_probe_crosses_expiry_without_starting_a_host_write(self):
        (self.directory / "binding.json").unlink()
        _, first, notice = self.initial("probe-expiry")
        self.assertTrue(first["scheduled"])
        self.bind([CHAT])
        original = wake._ready

        def finishes_late(*args, **kwargs):
            result = original(*args, **kwargs)
            self.now += wake.WINDOW + 10
            return result

        with patch.object(wake, "_ready", side_effect=finishes_late):
            self.assertEqual(self.recover(notice)["status"], "expired")
        self.assertFalse(self.writes)

    def test_host_receipt_after_expiry_is_preserved_when_write_already_started(self):
        (self.directory / "binding.json").unlink()
        _, first, notice = self.initial("receipt-late")
        self.assertTrue(first["scheduled"])
        self.bind([CHAT])

        def observe_after_deadline(*args):
            self.now += wake.WINDOW + 10
            return self.observe(*args)

        with patch.object(ag, "_observe_submission", side_effect=observe_after_deadline):
            self.assertEqual(self.recover(notice)["status"], "wake_accepted")
        self.assertEqual(wake.observation(self.root, "receipt-late"), {"placement": "original_session"})
        self.assertEqual(len(self.writes), 1)
