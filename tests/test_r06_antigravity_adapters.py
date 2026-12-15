"""R06 adapter and bilingual doc regression tests (Antigravity delta: AG-03, AG-04, AG-08, A3, A6, P1, C3)."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from src.adapters import antigravity as ag, codex, codex_receiver, delivery_contract, dsh, opencode, portable, sessions
from src.runtime import mail_contact, messages, wake_source


PORTABLE_HOST_STUB = """
import json, sys
notice = json.loads(sys.stdin.buffer.read().decode('utf-8'))
forced_placement = sys.argv[1]
ack = {k: notice[k] for k in ('protocol', 'client', 'session', 'message_id', 'notice_id')}
ack.update(status='accepted', placement=forced_placement)
print(json.dumps(ack))
"""


class PortableQueueAndReplayTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.sender = {"device": "peer-pc", "client": "claude", "session": str(uuid4())}
        self.target = {"device": "local-pc", "client": "custom-host", "session": "chat-42"}
        self.forced_placement = "current_turn"
        self.enterContext(patch.object(portable, "_invoke", side_effect=self._stub_invoke))

    def _stub_invoke(self, argv, frame, root, *, timeout, maximum):
        ack = {k: frame[k] for k in ("protocol", "client", "session", "message_id", "notice_id")}
        ack.update(status="accepted", placement=self.forced_placement)
        return ack

    def bind_portable(self, placement):
        self.forced_placement = placement
        argv = [sys.executable, str(self.root / "stub.py"), placement]
        (self.root / "config.json").write_text(json.dumps({
            "device": self.target["device"],
            "session_receivers": {self.target["client"]: {self.target["session"]: {"argv": argv}}},
            "peers": {"peer-pc": {"ssh": "peer-pc"}},
        }), encoding="utf-8")

    def deliver(self, msg_id):
        messages.handle(self.root, "deliver", {
            "id": msg_id, "text": "hello", "subject": "topic",
            "from": self.sender["device"], "to": self.target["device"],
            "sender_endpoint": self.sender, "recipient_identity": self.target,
            "recipient_endpoint": self.target,
        })

    def test_explicit_queue_clamps_current_turn_ack_to_next_turn_and_marks_replay(self):
        self.bind_portable("current_turn")
        self.deliver("q-clamp")
        first = sessions.submit(self.root, "q-clamp", self.target["session"], self.target["client"], force_queue=True)
        self.assertEqual((first["status"], first["host_placement"], first["delivery_mode"]),
                         ("queued", "next_turn", "queue"))
        spec = sessions.descriptor(self.target["client"])
        receipt = delivery_contract.acceptance(first, "queue", spec)
        self.assertEqual(receipt["scope"], "next_turn")
        self.assertFalse(receipt["current_turn"])
        attempt = mail_contact.native_attempt({
            "client": self.target["client"], "requested_delivery_mode": "queue", "delivery_mode": "queue",
            "transport": "local", "session_notification": first, "delivery_receipt": receipt,
        }, observed_at="2026-12-15T02:00:00+00:00")
        verdict = wake_source.honest(
            {"woken": True, "retry": "none", "reason": "admitted"},
            "accepted",
            {"session_status": first["status"], "delivery_receipt": {"scope": receipt["scope"]}, "native_attempt": attempt},
        )
        self.assertEqual((verdict["woken"], verdict["reason"]), ("unconfirmed", "queued_next_turn"))

        replay = sessions.submit(self.root, "q-clamp", self.target["session"], self.target["client"], force_queue=True)
        self.assertEqual((replay["status"], replay["host_placement"], replay["delivery_mode"]),
                         ("already_queued", "next_turn", "queue"))
        self.assertTrue(replay["duplicate"])
        self.assertTrue(replay["replayed"])
        self.assertTrue(replay["repeat_suppressed"])
        self.assertIn("first_admitted_at", replay)

        with closing(sqlite3.connect(self.root / "state/portable-notices.sqlite3")) as db:
            cols = [row[1] for row in db.execute("PRAGMA table_info(notices)")]
        self.assertEqual(cols, ["id", "placement"])

    def test_send_now_replayed_with_queue_keeps_stored_mode_and_conflicting_synthetic_ack_fails_closed(self):
        self.bind_portable("current_turn")
        self.deliver("sn-1")
        first = sessions.submit(self.root, "sn-1", self.target["session"], self.target["client"], steer=True)
        self.assertEqual((first["status"], first["delivery_mode"]), ("admitted", "send_now"))
        replay = sessions.submit(self.root, "sn-1", self.target["session"], self.target["client"], force_queue=True)
        self.assertEqual(replay["status"], "already_admitted")
        self.assertEqual(replay["delivery_mode"], "send_now")
        self.assertEqual(replay["requested_delivery_mode"], "queue")
        self.assertTrue(replay["replayed"] and replay["repeat_suppressed"])

        spec = sessions.descriptor(self.target["client"])
        conflicting = {
            "ok": True, "status": "admitted", "admission_evidence": "portable_host_ack",
            "host_placement": "current_turn", "delivery_mode": "queue",
        }
        self.assertEqual(delivery_contract.acceptance(conflicting, "queue", spec)["scope"], "unknown")

        # Codex pre-review #2: valid original_session queue must stay original_session (no conflict),
        # and missing/invalid host_placement must stay unknown (never next_turn).
        orig_queue = {
            "ok": True, "status": "admitted", "admission_evidence": "portable_host_ack",
            "host_placement": "original_session", "delivery_mode": "queue",
        }
        self.assertEqual(delivery_contract.acceptance(orig_queue, "queue", spec)["scope"], "original_session")
        missing_placement = {
            "ok": True, "status": "admitted", "admission_evidence": "portable_host_ack",
            "delivery_mode": "queue",
        }
        self.assertEqual(delivery_contract.acceptance(missing_placement, "queue", spec)["scope"], "unknown")

    def test_legacy_portable_current_turn_without_notice_times_never_upgrades_to_current_turn(self):
        # Codex pre-review #1: legacy two-column notices(id, 'current_turn') lacking notice_times
        self.bind_portable("current_turn")
        self.deliver("leg-1")
        (self.root / "state").mkdir(parents=True, exist_ok=True)
        notice_id = "wake-xdev-" + __import__("hashlib").sha256(
            json.dumps([portable.PROTOCOL, self.target["client"], self.target["session"], "leg-1"], separators=(",", ":")).encode()
        ).hexdigest()
        with closing(sqlite3.connect(self.root / "state/portable-notices.sqlite3")) as db, db:
            db.execute("CREATE TABLE notices(id TEXT PRIMARY KEY, placement TEXT NOT NULL)")
            db.execute("INSERT INTO notices VALUES (?, 'current_turn')", (notice_id,))

        replay_q = sessions.submit(self.root, "leg-1", self.target["session"], self.target["client"], force_queue=True)
        self.assertEqual(replay_q["delivery_mode"], "unknown")
        self.assertEqual(replay_q["host_placement"], "original_session")
        self.assertTrue(replay_q["requires_delivery_verification"])
        self.assertTrue(replay_q["replayed"] and replay_q["repeat_suppressed"])
        spec = sessions.descriptor(self.target["client"])
        acc = delivery_contract.acceptance(replay_q, "queue", spec)
        self.assertEqual(acc["scope"], "original_session")
        self.assertFalse(acc["current_turn"])


class DshReplayAndPromotionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "config.json").write_text(json.dumps({"device": "station"}), encoding="utf-8")
        self.chat = "session-" + str(uuid4())
        self.binding = {
            "profile": "default", "directory": self.root / "state/dsh/default",
            "sessions": [self.chat], "pid": os.getpid(), "features": ["inspect_queue", "steer", "promote"],
        }
        self.enterContext(patch.object(dsh, "_binding", return_value=self.binding))

    def deliver(self, msg_id):
        target = {"device": "station", "client": "dsh", "session": self.chat}
        messages.handle(self.root, "deliver", {
            "id": msg_id, "text": "body", "subject": "sub", "from": "station", "to": "station",
            "sender_endpoint": target, "recipient_identity": target, "recipient_endpoint": target,
        })

    def test_queue_replay_preserves_next_turn_contract_even_after_failed_promotion(self):
        self.deliver("dsh-q1")
        calls = []

        def fake_exchange(binding, body, call_id):
            calls.append(body["op"])
            if body["op"] == "inspect":
                return {"status": "ready", "active": True, "running": True}
            if body["op"] == "notify":
                return {"status": "accepted", "accepted": True, "api": "sessionController.prompt", "host_id": "h1"}
            if body["op"] == "promote":
                return {"status": "steer_unavailable", "error_code": "DSH_STEER_UNAVAILABLE", "original_admitted": True}
            raise AssertionError(body["op"])

        with patch.object(dsh, "_exchange", side_effect=fake_exchange):
            first = dsh.submit(self.root, "dsh-q1", self.chat, steer=False)
            self.assertEqual((first["status"], first["delivery_mode"]), ("admitted", "queue"))
            self.assertEqual(delivery_contract.acceptance(first, "queue")["scope"], "next_turn")

            replay = dsh.submit(self.root, "dsh-q1", self.chat, steer=False)
            self.assertEqual((replay["status"], replay["delivery_mode"]), ("already_admitted", "queue"))
            self.assertTrue(replay["replayed"] and replay["repeat_suppressed"])
            self.assertEqual(delivery_contract.acceptance(replay, "queue")["scope"], "next_turn")

            failed_promo = dsh.submit(self.root, "dsh-q1", self.chat, steer=True)
            self.assertFalse(failed_promo["ok"])
            self.assertEqual(failed_promo["status"], "steer_unavailable")

            replay_after_failed = dsh.submit(self.root, "dsh-q1", self.chat, steer=False)
            self.assertEqual(replay_after_failed["delivery_mode"], "queue")
            self.assertNotIn("promotion", replay_after_failed)
            self.assertEqual(delivery_contract.acceptance(replay_after_failed, "queue")["scope"], "next_turn")

    def test_plugin_cached_ack_and_successful_promotion_preserve_replay_and_promotion_facts(self):
        self.deliver("dsh-cached")

        def cached_exchange(binding, body, call_id):
            if body["op"] == "inspect":
                return {"status": "ready", "active": True, "running": True}
            return {"status": "accepted", "accepted": True, "api": "sessionController.prompt",
                    "host_id": "h1", "replayed": True}

        with patch.object(dsh, "_exchange", side_effect=cached_exchange):
            res = dsh.submit(self.root, "dsh-cached", self.chat, steer=True)
        self.assertEqual(res["status"], "already_admitted")
        self.assertTrue(res["replayed"] and res["repeat_suppressed"])

        self.deliver("dsh-promo")
        step = {"n": 0}

        def promo_exchange(binding, body, call_id):
            if body["op"] == "inspect":
                return {"status": "ready", "active": True, "running": True}
            if body["op"] == "notify":
                return {"status": "accepted", "accepted": True, "api": "sessionController.prompt", "host_id": "h1"}
            step["n"] += 1
            if step["n"] == 1:
                return {"status": "promoted", "accepted": True, "api": "sessionController.updateQueue",
                        "item_id": "i1", "from_placement": "queued", "to_placement": "steering"}
            return {"status": "already_steering", "accepted": True, "api": "sessionController.state",
                    "item_id": "i1", "to_placement": "steering"}

        with patch.object(dsh, "_exchange", side_effect=promo_exchange):
            dsh.submit(self.root, "dsh-promo", self.chat, steer=False)
            promoted = dsh.submit(self.root, "dsh-promo", self.chat, steer=True)
            self.assertEqual(promoted["status"], "admitted")
            self.assertEqual(promoted["promotion"]["status"], "promoted")
            again = dsh.submit(self.root, "dsh-promo", self.chat, steer=True)
            self.assertEqual(again["status"], "already_admitted")
            self.assertTrue(again["replayed"] and again["repeat_suppressed"])
            self.assertEqual(again["promotion"]["status"], "already_steering")
        # Direct SQLite fast-path hit on promoted=1 never calls _exchange again (step["n"] stays 1)
        self.assertEqual(step["n"], 1)

        # Cached responses/<promotion_call_id>.json with status='promoted' and replayed=True must also mark already_admitted
        self.deliver("dsh-promo-cached")
        with patch.object(dsh, "_exchange", side_effect=[
            {"status": "ready", "active": True, "running": True},
            {"status": "accepted", "accepted": True, "api": "sessionController.prompt", "host_id": "h1"},
            {"status": "promoted", "accepted": True, "api": "sessionController.updateQueue",
             "item_id": "i2", "from_placement": "queued", "to_placement": "steering", "replayed": True},
        ]):
            dsh.submit(self.root, "dsh-promo-cached", self.chat, steer=False)
            cached_promo = dsh.submit(self.root, "dsh-promo-cached", self.chat, steer=True)
        self.assertEqual(cached_promo["status"], "already_admitted")
        self.assertTrue(cached_promo["replayed"] and cached_promo["repeat_suppressed"])

    def test_dsh_response_file_cache_hit_marks_replayed(self):
        bridge_dir = self.root / "state/dsh/default"
        (bridge_dir / "requests").mkdir(parents=True, exist_ok=True)
        (bridge_dir / "responses").mkdir(parents=True, exist_ok=True)
        token = "11" * 32
        binding = {**self.binding, "directory": bridge_dir, "token": token}
        call_id = str(uuid4())
        req_id = str(uuid4())
        body = json.dumps({
            "profile": "default", "call_id": call_id, "session": self.chat,
            "request_id": req_id, "status": "accepted", "accepted": True,
            "api": "sessionController.prompt",
        }, separators=(",", ":"))
        mac = __import__("hmac").new(bytes.fromhex(token), body.encode(), __import__("hashlib").sha256).hexdigest()
        (bridge_dir / "responses" / f"{call_id}.json").write_text(
            json.dumps({"body": body, "mac": mac}), encoding="utf-8"
        )
        ans = dsh._exchange(binding, {"op": "notify", "profile": "default", "call_id": call_id,
                                      "session": self.chat, "request_id": req_id}, call_id)
        self.assertTrue(ans["replayed"])


class OpenCodeCodexAntigravityAndDocsTests(unittest.TestCase):
    def test_opencode_conflicting_returned_delivery_downgrades_to_unknown_and_never_resubmits(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with (
            patch.object(opencode.messages, "handle", return_value={
                "status": "received", "message": {"from": "laptop", "text": "hi"},
            }),
            patch.object(opencode, "_cli", return_value=Path("opencode-cli.exe")),
            patch.object(opencode, "_active_sessions", return_value={}),
            patch.object(opencode.subprocess, "run") as run_host,
        ):
            def mismatch_run(argv, **kwargs):
                body = json.loads(argv[-1])
                return subprocess.CompletedProcess(
                    argv, 0, stdout=json.dumps({"data": {"id": body["id"], "delivery": "queue"}}).encode()
                )

            run_host.side_effect = mismatch_run
            first = opencode.submit(root, "m-1", "ses_demo", steer=True)
            self.assertFalse(first["ok"])
            self.assertEqual((first["outcome"], first["error_code"], first["delivery_mode"], first["reported_delivery_mode"]),
                             ("unknown", "OPENCODE_DELIVERY_UNVERIFIED", "unknown", "queue"))
            self.assertEqual(delivery_contract.acceptance(first, "send_now")["scope"], "unknown")

            second = opencode.submit(root, "m-1", "ses_demo", steer=True)
            self.assertEqual((second["status"], second["delivery_mode"]), ("already_admitted", "unknown"))
            self.assertTrue(second["requires_delivery_verification"])
            self.assertTrue(second["replayed"] and second["repeat_suppressed"])
            run_host.assert_called_once()

            # Codex pre-review #3: non-enum delivery string never leaked; promotion_required & admitted=0 mark repeat_suppressed
            run_host.side_effect = lambda argv, **kw: subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps({"data": {"id": json.loads(argv[-1])["id"], "delivery": "secret-host-string"}}).encode()
            )
            non_enum = opencode.submit(root, "m-2", "ses_demo", steer=True)
            self.assertEqual(non_enum["reported_delivery_mode"], "invalid")
            self.assertNotIn("secret-host-string", json.dumps(non_enum))

            run_host.side_effect = lambda argv, **kw: subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps({"data": {"id": json.loads(argv[-1])["id"]}}).encode()
            )
            opencode.submit(root, "m-3", "ses_demo", steer=False)
            promo_req = opencode.submit(root, "m-3", "ses_demo", steer=True)
            self.assertEqual(promo_req["status"], "promotion_required")
            self.assertTrue(promo_req["replayed"] and promo_req["repeat_suppressed"])

    def test_codex_and_antigravity_replays_and_physical_client_helper(self):
        self.assertEqual(sessions.physical_client("claude-channel"), "claude")
        self.assertEqual(sessions.physical_client("codebuddy-channel"), "workbuddy")
        self.assertEqual(sessions.physical_client("claude"), "claude")

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        thread = str(uuid4())
        _, receipt, notice_hash = codex_receiver._notice_inputs(thread, "short notice", "msg-1")
        prev = codex_receiver._previous(
            {"notice_hash": notice_hash, "status": "admitted", "attempted_at": "2026-12-15T01:00:00.000+00:00"},
            receipt,
            notice_hash,
        )
        self.assertEqual(prev["status"], "already_admitted")
        self.assertTrue(prev["replayed"] and prev["repeat_suppressed"])
        self.assertEqual(prev["first_attempted_at"], "2026-12-15T01:00:00.000+00:00")

        with closing(codex._admissions(root)) as db, db:
            db.execute("INSERT INTO admissions VALUES (?,?,?,?,?,?,1)",
                       (thread, "msg-q", "wake-xdev-1", str(root), "codex.exe", str(uuid4())))
            q_replay = codex._existing(db, {"session": thread, "message_id": "msg-q", "codex_home": str(root)})
        self.assertEqual(q_replay["status"], "already_queued")
        self.assertTrue(q_replay["replayed"] and q_replay["repeat_suppressed"])

        ag_dir = root / "state/antigravity-native"
        ag_dir.mkdir(parents=True)
        chat = str(uuid4())
        notice_id = "wake-xdev-" + __import__("hashlib").sha256(f"{chat}\nag-1".encode()).hexdigest()[:24]
        notice = f'[xdev external AI notice {notice_id}, from device "peer"] hi ag-1'
        with (
            patch.object(ag, "_native", return_value={"response": {"conversationMetadata": {"metadata": {
                "rootConversationId": chat, "parentConversationId": "", "nestingDepth": 0, "projectId": "p1",
            }}}}),
            patch.object(ag, "_observe_submission", return_value=(
                {"kind": "native_original_session_notice", "created_at": "2026-12-15T01:02:03Z"}, ag.TRACE_IMMEDIATE
            )),
        ):
            first = ag._handle(ag_dir, "agentapi", [chat], {
                "op": "notify", "session": chat, "message_id": "ag-1", "notice_id": notice_id, "notice": notice,
            })
            second = ag._handle(ag_dir, "agentapi", [chat], {
                "op": "notify", "session": chat, "message_id": "ag-1", "notice_id": notice_id, "notice": notice,
            })
        self.assertEqual(first["status"], "admitted")
        self.assertEqual(second["status"], "already_admitted")
        self.assertTrue(second["replayed"] and second["repeat_suppressed"])
        self.assertEqual(second["first_admitted_at"], "2026-12-15T01:02:03Z")
        self.assertNotIn("_first_admitted_at", second["native_notice"])

    def test_bilingual_docs_line_parity_and_r06_reason_coverage(self):
        repo = Path(__file__).resolve().parents[1]
        pairs = (
            ("README.md", "README.en.md"),
            ("product/README.md", "product/README.en.md"),
            ("product/CLIENTS.md", "product/CLIENTS.en.md"),
            ("product/RELEASE-NOTES.md", "product/RELEASE-NOTES.en.md"),
            ("product/CHANGELOG.md", "product/CHANGELOG.en.md"),
            ("product/AI-DEPLOY.md", "product/AI-DEPLOY.en.md"),
        )
        for zh_rel, en_rel in pairs:
            zh_lines = (repo / zh_rel).read_text(encoding="utf-8").splitlines()
            en_lines = (repo / en_rel).read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(zh_lines), len(en_lines), f"line parity mismatch: {zh_rel} vs {en_rel}")

        required_reasons = (
            "hook_signal_written", "mailbox_wake_unverified", "admitted_take_up_unreported",
            "wake_report_inconsistent", "wake_verdict_unverified",
            "engine_exited", "hook_not_started",
            "host_attempt_recorded", "host_result_unconfirmed", "no_recovery_requested",
            "recipient_retry_recorded", "recovery_window_ended", "retry_not_scheduled",
            "withdrawn", "worker_unconfirmed",
        )
        for rel in ("product/CLIENTS.md", "product/CLIENTS.en.md"):
            text = (repo / rel).read_text(encoding="utf-8")
            for code in required_reasons:
                self.assertIn(code, text, f"{code} missing from {rel}")
            self.assertNotIn("只少了迟到回信补查和排队信状态判断这两处修正", text)
            self.assertNotIn("lacks only this release's two fixes", text)

        for rel in ("product/RELEASE-NOTES.md", "product/RELEASE-NOTES.en.md"):
            text = (repo / rel).read_text(encoding="utf-8")
            self.assertIn("hook_signal_written", text)
            self.assertIn("admitted_take_up_unreported", text)
            self.assertNotIn("只少了迟到回信补查和排队信状态判断这两处修正", text)
            self.assertNotIn("lacks only this release's two fixes", text)

        for rel in ("product/CHANGELOG.md", "product/CHANGELOG.en.md"):
            first_heading = (repo / rel).read_text(encoding="utf-8").splitlines()[4]
            self.assertIn("2026-12-15", first_heading)


if __name__ == "__main__":
    unittest.main()
