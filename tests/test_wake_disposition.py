"""Every unsuccessful host attempt leaves an actionable, body-free result for the original ID."""
import ast
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from src.adapters import caller_context, inprocess_cli, sessions
from src.cli import contact
from src.runtime import mail_contact, wake_recovery


class WakeDisposition(unittest.TestCase):
    def classify(self, native, *, retry=None, mode="send_now", scope="unknown", intent="request_reply"):
        submission = {"id": "sample", "transport": "local", "session_notification": native, "requested_delivery_mode": mode,
                      "delivery_receipt": {"scope": scope}}
        route = mail_contact.native_attempt(submission)
        return contact._wake_action(route, retry or {"state": "not_reported"}, intent)

    def test_every_registered_adapter_and_portable_fallback_uses_the_same_disposition(self):
        for client in (*sessions.ADAPTERS, "example-editor"):
            descriptor = sessions.descriptor(client)
            with self.subTest(client=client):
                denied = {"status": "requires_activation", "ok": False}
                # Keep the store and dispatch real, and replace only the host-facing write and worker.
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    (root / "config.json").write_text(json.dumps({"device": "station", "peers": {}}))
                    local_id = "00000000-0000-4000-8000-000000000042"
                    target = descriptor.get("session_prefix", "") + local_id
                    if descriptor["session_kind"] == "pattern":
                        target = "ses_review"
                    with (caller_context.bind_dsh("session-00000000-0000-4000-8000-000000000001"),
                          patch.object(sessions, "notify", return_value=denied) as host,
                          patch("src.runtime.wake_worker.ensure", return_value="running")):
                        sent = inprocess_cli.invoke(["msg", "send", "--to", "station", "--client", client,
                            "--session", target, "--id", "letter", "--subject", "Review", "--text", "Please check",
                            "--intent", "request_reply", "--queue", "--wait-reply", "0"], root=root)
                        self.assertEqual(sent.get("delivery", {}).get("state"), "pending_wake", sent)
                        checked = inprocess_cli.invoke(["msg", "status", "letter"], root=root)
                        for result in (sent, checked):
                            self.assertEqual(result["follow_up"]["wake_action"]["state"], "recovery_scheduled")
                        host.assert_called_once()

    def test_contradictory_native_evidence_never_allows_another_write(self):
        denied = {"status": "requires_activation", "ok": False}
        self.assertEqual(self.classify(denied, retry={"state": "not_scheduled"})["reason"], "retry_not_scheduled")
        self.assertEqual(self.classify(denied, intent="inform")["reason"], "no_recovery_requested")
        for key in wake_recovery.WRITE_EVIDENCE:
            with self.subTest(key=key):
                result = self.classify({**denied, key: True})
                self.assertEqual(result["state"], "check_same_id")
                self.assertIs(result["resend"], False)

    def test_known_failures_and_future_or_contradictory_results(self):
        for status in ("target_mismatch", "address_mismatch", "recalled", "archived", "receipt_suppressed"):
            self.assertEqual(self.classify({"status": status, "ok": False}), {"state": "stopped", "reason": status})
        result = self.classify({"status": "unsupported", "submitted": False, "error_code": "HOST_PLACEMENT_UNAVAILABLE"})
        self.assertEqual(result, {"state": "stopped", "reason": "HOST_PLACEMENT_UNAVAILABLE"})
        for native in ({"status": "requires_activation", "outcome": "unknown"}, {"status": "unknown"},
                       {"status": "promotion_required", "original_accepted": True},
                       {"status": "input_surface_accepted", "ok": True}, {"status": "fixture_added_status"},
                       {"status": "target_mismatch", "submitted": True}, {"status": []}, {}):
            self.assertEqual(self.classify(native), {"state": "check_same_id", "reason": "host_result_unconfirmed",
                                                    "resend": False}, native)

    def test_live_row_or_expiry_overrides_an_old_scheduled_result(self):
        remote = {"outcome": "refused_before_write", "transport": "ssh-mail"}
        self.assertIs(contact._wake_action(remote, {"state": "not_reported"}, "inform")["resend"], False)
        self.assertEqual(contact._wake_action(remote, {"state": "not_observed", "scheduled": True},
                                             "request_reply")["source"], "send_time_report")
        for row, state, reason in (({"state": "window_ended", "scheduled": True}, "stopped", "recovery_window_ended"),
                                   ({"state": "stopped", "stop_code": "authorization_revoked"}, "stopped", "authorization_revoked"),
                                   ({"state": "attempt_claimed"}, "check_same_id", "host_attempt_recorded"),
                                   ({"state": "pending", "worker_at_report": "start_failed"}, "recovery_scheduled", "worker_unconfirmed"),
                                   ({"state": "unknown", "scheduled": True}, "check_same_id", "host_result_unconfirmed")):
            self.assertEqual(self.classify({"status": "unknown"}, retry=row)["state"], state)
            self.assertEqual(self.classify({"status": "unknown"}, retry=row)["reason"], reason)

    def test_codex_explicit_queue_distinguishes_missing_cli_and_lost_ack(self):
        from src.adapters import codex

        session = "00000000-0000-4000-8000-000000000042"
        for acknowledged in (True, False):
            with self.subTest(acknowledged=acknowledged), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "config.json").write_text(json.dumps({"device": "station", "peers": {}}))
                executable = root / "codex.exe"
                mid = "queue-preflight"

                def submit(argv, **kwargs):
                    self.assertEqual(argv[:5], [str(executable), "queue", "--thread", session, "--message"])
                    self.assertIn(mid, argv[5])
                    if not acknowledged:
                        raise subprocess.TimeoutExpired(argv, 45)
                    ack = f"Queued message 00000000-0000-4000-8000-000000000001 for thread {session}."
                    return subprocess.CompletedProcess(argv, 0, stdout=ack.encode(), stderr=b"")

                with (caller_context.bind_dsh("session-00000000-0000-4000-8000-000000000001"),
                      patch.dict(os.environ, {"XDEV_CODEX_HOME": str(root), "XDEV_CODEX_CLI": str(executable)}),
                      patch.object(codex.subprocess, "run", side_effect=submit) as writer,
                      patch("src.runtime.wake_worker.ensure", return_value="running")):
                    sent = inprocess_cli.invoke(["msg", "send", "--to", "station", "--client", "codex",
                        "--session", session, "--id", mid, "--subject", "Review", "--text", "Check",
                        "--intent", "request_reply", "--queue", "--wait-reply", "0"], root=root)
                    checked = inprocess_cli.invoke(["msg", "status", mid], root=root)
                    for report in (sent, checked):
                        follow_up = report["follow_up"]
                        self.assertEqual(follow_up["wake_action"]["state"], "recovery_scheduled")
                        self.assertEqual(follow_up["native_route"]["outcome"], "refused_before_write")
                        self.assertEqual(follow_up["native_route"]["error_code"], "CODEX_QUEUE_CLI_UNAVAILABLE")
                    blocked = wake_recovery.recover(root, mid, route="local")
                    self.assertEqual(blocked["status"], "pending")
                    writer.assert_not_called()
                    executable.touch()
                    with patch.object(wake_recovery, "_now", return_value=wake_recovery.next_due(root) + 1):
                        result = wake_recovery.recover(root, mid, route="local")
                        self.assertEqual(result["id"], mid)
                        self.assertEqual(result["status"], "wake_accepted" if acknowledged else "wake_unconfirmed")
                        self.assertEqual(result["delivery_receipt"]["scope"], "next_turn" if acknowledged else "unknown")
                        self.assertEqual(wake_recovery.tick(root, route="local")["processed"], 0)
                        self.assertEqual(wake_recovery.recover(root, mid, route="local")["status"], result["status"])
                    writer.assert_called_once()
                    final = inprocess_cli.invoke(["msg", "status", mid], root=root)
                    self.assertEqual(final["delivery"]["state"], "queued" if acknowledged else "pending_wake")
                    if not acknowledged:
                        self.assertEqual(final["follow_up"]["wake_action"]["state"], "check_same_id")

    def test_runtime_assigned_host_status_or_conflicting_write_never_reopens_original(self):
        # A host may compute a status or add write evidence after constructing its reply.
        cases = (("future_result", None, False, False, "check_same_id"),
                 ("future_result", "not_submitted", False, False, "stopped"),
                 ("future_result", "not_submitted", False, True, "check_same_id"),
                 ("activation", "not_submitted", True, False, "check_same_id"))
        for suffix, outcome, wrote, ok, expected in cases:
            with self.subTest(suffix=suffix, outcome=outcome, ok=ok), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "config.json").write_text(json.dumps({"device": "station", "peers": {}}))

                def respond(*args, **kwargs):
                    response = {"ok": ok}
                    if outcome is not None:
                        response["outcome"] = outcome
                    response["status"] = "requires_" + suffix
                    response["native_write_attempted"] = wrote
                    return response

                with (caller_context.bind_dsh("session-00000000-0000-4000-8000-000000000001"),
                      patch.object(sessions, "notify", side_effect=respond) as host,
                      patch("src.runtime.wake_worker.ensure", return_value="running")):
                    mid = "dynamic-host-status"
                    sent = inprocess_cli.invoke(["msg", "send", "--to", "station", "--client", "sample-host",
                        "--session", "review-room", "--id", mid, "--subject", "Review", "--text", "Check",
                        "--intent", "request_reply", "--wait-reply", "0"], root=root)
                    checked = inprocess_cli.invoke(["msg", "status", mid], root=root)
                    for report in (sent, checked):
                        action = report["follow_up"]["wake_action"]
                        self.assertEqual(action["state"], expected)
                        if expected == "check_same_id":
                            self.assertIs(action["resend"], False)
                    self.assertEqual(wake_recovery.tick(root, route="local")["processed"], 0)
                    self.assertEqual(host.call_count, 1)
                    self.assertEqual(host.call_args.args[1]["id"], mid)

    def test_review_new_native_status_literals_at_the_adapter_boundary(self):
        # Covers submit and its local helpers, including the native sidecar and Channels.
        # An adapter can also return a dynamic host response. Unknown responses are
        # exercised above and never permit another write. Probe-only states are internal.
        # already_steering: dsh's own promotion sub-status inside an already_admitted result, never the top-level status.
        internal = {"not_registered", "ready", "unavailable_before_submit", "no_matching_host", "already_steering"}
        observed = {"admitted", "already_admitted", "queued", "already_queued", "already_read", "input_surface_accepted"}
        stop = {"recalled", "receipt_suppressed", "target_mismatch", "address_mismatch", "unsupported", "unsupported_notice"}
        ambiguous = {"unknown", "binding_unverified", "out_of_scope", "rejected", "promotion_required",
                     "legacy_attempt_present", "not_pending", "steer_unavailable"}
        known = observed | stop | ambiguous | internal | wake_recovery.REJECTIONS
        modules = {descriptor["module"] for descriptor in sessions.ADAPTERS.values()}
        modules.update({"src.adapters.sessions", "src.adapters.portable", "src.adapters.official_channel",
                        "src.adapters.codex_receiver", "src.adapters.claude_file_hook"})
        for module in sorted(modules):
            source = Path(importlib.util.find_spec(module).origin).read_text(encoding="utf-8")
            functions = {n.name: n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef)}
            todo = list(functions.keys() & {"submit", "notify", "peek", "_handle", "submit_locked"})
            seen, statuses = set(), set()
            while todo:
                name = todo.pop()
                if name in seen:
                    continue
                seen.add(name)
                for node in ast.walk(functions[name]):
                    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in functions:
                        todo.append(node.func.id)
                    if isinstance(node, ast.Dict):
                        for key, value in zip(node.keys, node.values):
                            if isinstance(key, ast.Constant) and key.value == "status":
                                choices = (value.body, value.orelse) if isinstance(value, ast.IfExp) else (value,)
                                statuses.update(x.value for x in choices if isinstance(x, ast.Constant) and isinstance(x.value, str))
            self.assertFalse(statuses - known, (module, statuses - known))
