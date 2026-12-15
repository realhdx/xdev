"""Regression tests for authenticated, session-addressed broker delivery."""

from concurrent.futures import ThreadPoolExecutor
import asyncio
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from src.runtime import messages, session_relay as relay


class SessionRelayTests(unittest.TestCase):
    def test_not_submitted_survives_projection_and_conflicting_write_stays_unknown(self):
        (self.dest.root / "state").mkdir(exist_ok=True)
        for identifier, extra, expected in (("stopped", {}, "not_submitted"),
                                            ("uncertain", {"native_write_attempted": True}, "unknown")):
            notice = {"id": identifier, "client": "workbuddy", "session": self.b["session"]}
            host = {"status": "unsupported_notice", "outcome": "not_submitted", "ok": False, **extra}
            with patch.object(relay, "_guarded_native", return_value=host) as call:
                initial = relay._notify_once(self.dest.root, notice, True)
                repeat = relay._notify_once(self.dest.root, notice, True)
            self.assertEqual((initial["outcome"], repeat["outcome"]), (expected, expected))
            call.assert_called_once()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(patch("src.runtime.wake_worker.ensure", return_value="started"))
        base = Path(temp.name)
        self.key = base / "shared.key"
        self.key.write_text("ab" * 32)
        password = base / "password"
        password.write_text("test-secret")
        self.a = {"device": "alpha", "client": "writer", "session": "editor/1"}
        self.b = {"device": "beta", "client": "reviewer", "session": "原会话-2"}
        for endpoint, peer in ((self.a, self.b), (self.b, self.a)):
            device, other = endpoint["device"], peer["device"]
            root = base / device
            root.mkdir()
            (root / "config.json").write_text(json.dumps({"device": device,
                "peers": {other: {"mail_transport": "relay"}},
                "session_relay": {"url": "nats://127.0.0.1:4222", "user": device, "password_file": str(password),
                    "peers": {other: {"key_file": str(self.key),
                        "receivers": [{"client": endpoint["client"], "session": endpoint["session"]}]}}}}))
        self.source, self.dest = (relay._Settings(base / device) for device in ("alpha", "beta"))
        self.letter = {"envelope_version": 2, "id": "id-1", "from": "alpha", "to": "beta", "text": "交接原稿",
                       "subject": "原稿", "sender_endpoint": self.a, "reply_endpoint": self.a,
                       "recipient_endpoint": self.b, "recipient_identity": self.b}
        self.notice = {"id": "id-1", "client": "reviewer", "session": "原会话-2"}

    def packed(self, **updates):
        return relay._packet(self.source, {**self.letter, **updates}, self.notice)

    def test_peer_app_scope_allows_new_addresses_and_honors_profile_boundaries(self):
        config_path = self.dest.root / "config.json"
        config = json.loads(config_path.read_text())
        peer = config["session_relay"]["peers"]["alpha"]
        peer.pop("receivers")
        peer["receiver_apps"] = ["reviewer", "codex"]
        config_path.write_text(json.dumps(config))
        dest = relay._Settings(self.dest.root)
        fresh = {**self.b, "session": "created-after-setup"}
        self.assertTrue(dest.allows("alpha", fresh))
        self.assertFalse(dest.allows("alpha", {**fresh, "client": "unselected"}))
        self.assertFalse(dest.allows("alpha", {**fresh, "device": "alpha"}))
        profiled = {"device": "beta", "client": "codex", "session": "016d840d-afbc-4631-930c-6f2170815a13",
                    "codex_home": r"C:\PrivateProfile"}
        self.assertFalse(dest.allows("alpha", profiled))
        self.assertEqual(relay._unpack(dest, *relay._packet(self.source, {**self.letter,
            "recipient_endpoint": fresh, "recipient_identity": fresh}, {**self.notice, "session": fresh["session"]}))[0], "alpha")

    def test_authenticated_both_device_and_session(self):
        topic, wire = self.packed()
        self.assertEqual(topic, "xdev.session.v1.beta.alpha")
        self.assertEqual(relay._unpack(self.dest, topic, wire), ("alpha", self.letter, self.notice, False))
        for wrong in ("aicollab.inbox.beta", "xdev.session.v1.beta.stranger", "xdev.session.v1.alpha.beta"):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                relay._unpack(self.dest, wrong, wire)
        changed = json.loads(wire)
        changed["envelope"]["text"] += "!"
        with self.assertRaisesRegex(ValueError, "authentication"):
            relay._unpack(self.dest, topic, json.dumps(changed).encode())
        with self.assertRaisesRegex(ValueError, "addressed chat"):
            relay._packet(self.source, self.letter, {**self.notice, "session": "different"})
        with self.assertRaises(ValueError):
            self.packed(sender_endpoint=None)
        with self.assertRaises(ValueError):
            self.packed(kind="receipt", reply_to="orig")
        with self.assertRaises(ValueError):
            self.packed(kind="message", reply_to="orig")
        with self.assertRaises(ValueError):
            relay._packet(self.source, self.letter, {**self.notice, "command": "untrusted"})

    def test_independent_display_names_route_both_ways_using_paired_identity(self):
        for root, local_id, local_name, peer_id, peer_name in (
                (self.source.root, "alpha", "Office", "beta", "CloudHost"),
                (self.dest.root, "beta", "MyWorker", "alpha", "PartnerMachine")):
            file = root / "config.json"
            cfg = json.loads(file.read_text())
            cfg.update(device=local_name, aliases=[local_id], identity_key=local_id,
                       peers={peer_name: {"aliases": [peer_id], "identity_key": peer_id, "mail_transport": "relay"}})
            file.write_text(json.dumps(cfg))
        first, second = relay._Settings(self.source.root), relay._Settings(self.dest.root)
        for source, dest, sender, recipient, wire_names in (
            (first, second, {**self.a, "device": "Office"}, {**self.b, "device": "CloudHost"}, ("alpha", "beta")),
            (second, first, {**self.b, "device": "MyWorker"}, {**self.a, "device": "PartnerMachine"}, ("beta", "alpha"))):
            letter = {**self.letter, "from": sender["device"], "to": recipient["device"], "sender_endpoint": sender,
                      "reply_endpoint": sender, "recipient_identity": recipient, "recipient_endpoint": recipient}
            notice = {"id": letter["id"], "client": recipient["client"], "session": recipient["session"]}
            peer, received, _, _ = relay._unpack(dest, *relay._packet(source, letter, notice))
            self.assertEqual((received["from"], received["to"]), wire_names)
            self.assertEqual((received["reply_endpoint"]["device"], received["recipient_identity"]["device"]), wire_names)
            self.assertTrue(dest.allows(peer, received["recipient_endpoint"]))

    def test_relay_validation_prevents_adapter_substitution_with_shared_chat_id(self):
        sid = "2606bdcc-6a43-41e1-8267-9ac02c5be1ff"
        target = {"device": "beta", "client": "claude-channel", "session": sid, "delivery": "queue"}
        letter = {**self.letter, "recipient_identity": {**self.b, "client": "claude", "session": sid},
                  "recipient_endpoint": target}
        with self.assertRaisesRegex(ValueError, "addressed receiver"):
            relay._packet(self.source, letter, {**self.notice, "client": "claude", "session": sid})

    def test_exact_local_grant_required_even_when_peer_authenticated(self):
        target = {**self.b, "session": "other"}
        topic, wire = relay._packet(self.source, {**self.letter, "recipient_identity": target, "recipient_endpoint": target},
                                    {**self.notice, "session": "other"})
        with patch.object(relay.sessions, "notify") as spy:
            result = relay._receive(self.dest, *relay._unpack(self.dest, topic, wire))
            self.assertEqual(result["inbox_status"], "received")
            self.assertEqual(result["session_notification"]["status"], "requires_receiver_binding")
            spy.assert_not_called()

    def test_concurrent_delivery_keeps_native_result_distinct_from_read(self):
        topic, wire = self.packed()
        args = relay._unpack(self.dest, topic, wire)
        native = {"ok": True, "status": "admitted", "delivery_mode": "send_now",
                  "admission_evidence": "portable_host_ack", "host_placement": "current_turn"}
        with patch.object(relay.sessions, "notify", return_value=native) as spy:
            with ThreadPoolExecutor(2) as pool:
                results = list(pool.map(lambda _: relay._receive(self.dest, *args), range(2)))
            self.assertEqual(sorted(r["inbox_status"] for r in results), ["duplicate", "received"])
            self.assertEqual(spy.call_count, 1)
            self.assertTrue(spy.call_args.args[1]["steer"])
            receipts = [r["session_notification"].get("delivery_receipt") for r in results]
            self.assertTrue(any(r and r["scope"] == "current_turn" for r in receipts))
            self.assertIsNone(messages.handle(self.dest.root, "wait", {"id": "id-1", "timeout": 0})["message"]["read_at"])
            messages.handle(self.dest.root, "receipt", {"id": "id-1", "reader_endpoint": self.b})
            self.assertEqual(relay._receive(self.dest, *args)["session_notification"]["status"], "already_read")
            self.assertEqual(spy.call_count, 1)

    def test_host_timeout_followed_by_replay_does_not_repeat_turn(self):
        args = relay._unpack(self.dest, *self.packed())
        with patch.object(relay.sessions, "notify", side_effect=TimeoutError("native outcome unknown")) as spy:
            self.assertEqual(relay._receive(self.dest, *args)["session_notification"]["status"], "unknown")
            self.assertTrue(relay._receive(self.dest, *args)["session_notification"]["repeat_suppressed"])
            self.assertEqual(spy.call_count, 1)

    def test_authorized_original_is_woken_after_initial_miss_and_reports_placement(self):
        from src.runtime import mail_lifecycle, wake_recovery
        request = relay._unpack(self.dest, *self.packed(communication_intent="request_reply"))
        native = {"ok": True, "status": "admitted", "admission_evidence": "portable_host_ack",
                  "host_placement": "current_turn"}
        with patch("src.runtime.wake_worker.ensure", return_value="started") as worker, \
                patch.object(relay.sessions, "notify", side_effect=[{"status": "requires_activation"}, native]) as host, \
                patch.object(wake_recovery, "_ready", return_value=True):
            stored = relay._receive(self.dest, *request)
            self.assertTrue(stored["wake_recovery"]["scheduled"])
            worker.assert_called_once_with(self.dest.root)
            grant = relay.wake_authorizer(self.dest.root, "relay")
            result = wake_recovery.tick(self.dest.root, route="relay", allows=grant)
            self.assertEqual(result["items"][0]["status"], "wake_accepted")
            self.assertEqual(wake_recovery.tick(self.dest.root, route="relay", allows=grant)["processed"], 0)
            self.assertEqual([call.args[1]["id"] for call in host.call_args_list], ["id-1", "id-1"])
        state = mail_lifecycle.apply(self.dest.root, {"op": "status", "id": "id-1", "actor": self.a,
                                    "operation_id": mail_lifecycle.HOST_PLACEMENT_QUERY},
                                    authenticated_peer="alpha", expected_target=self.b)
        self.assertEqual(state["host_placement"], "current_turn")
        self.assertIsNone(state["read_at"])

    def test_recovery_failure_does_not_change_inbox_or_native_acceptance(self):
        import sqlite3
        request = relay._unpack(self.dest, *self.packed())
        with patch.object(relay.sessions, "notify", return_value={"ok": True, "status": "queued"}), \
                patch("src.runtime.wake_recovery.remember", side_effect=sqlite3.OperationalError()):
            item = relay._receive(self.dest, *request)
        self.assertEqual(item["inbox_status"], "received")
        self.assertEqual(item["session_notification"]["delivery_receipt"]["scope"], "next_turn")
        self.assertEqual(item["wake_recovery"]["status"], "unverified")

    def test_managed_queue_recovery_uses_only_its_own_current_grant(self):
        from src.runtime import wake_recovery
        path = self.dest.root / "config.json"
        config = json.loads(path.read_text())
        config["managed_queue"] = {"peers": {"alpha": {"key_file": str(self.key), "receivers": [
            {"client": "reviewer", "session": self.b["session"]}]}}}
        path.write_text(json.dumps(config))
        auth = relay.wake_authorizer(self.dest.root, "sqs")
        self.assertTrue(auth("alpha", self.b))
        request = relay._unpack(self.dest, *self.packed(communication_intent="request_action"))
        with patch("src.runtime.wake_worker.ensure", return_value="started"), \
                patch.object(relay.sessions, "notify", return_value={"status": "requires_activation"}) as host:
            pending = relay._receive(self.dest, *request, route="sqs")["wake_recovery"]
            self.assertTrue(pending["scheduled"])
            config.pop("managed_queue")
            path.write_text(json.dumps(config))
            self.assertFalse(auth("alpha", self.b))
            self.assertTrue(relay.wake_authorizer(self.dest.root, "relay")("alpha", self.b))
            self.assertEqual(wake_recovery.tick(self.dest.root, route="sqs", allows=auth)["processed"], 1)
            host.assert_called_once()

    def test_relay_and_full_ssh_or_local_share_the_first_host_call_in_both_orders(self):
        native = {"ok": True, "status": "admitted", "admission_evidence": "portable_host_ack",
                  "host_placement": "current_turn"}
        from src.cli import main
        for ingress in ("local", "relay"):
            with self.subTest(ingress=ingress):
                identifier = "same-letter-" + ingress
                notice, letter = {**self.notice, "id": identifier}, {**self.letter, "id": identifier}
                messages.handle(self.dest.root, "deliver", letter)
                wire = relay._unpack(self.dest, *relay._packet(self.source, letter, notice))
                def local():
                    return main._request(self.dest.root, "ai", "notify", notice)
                def broker():
                    return relay._receive(self.dest, *wire)["session_notification"]
                first, second = (local, broker) if ingress == "local" else (broker, local)
                with patch.object(relay.sessions, "notify", return_value=native) as host:
                    first()
                    repeat = second()
                    self.assertEqual(repeat["status"], "already_accepted_by_host")
                    self.assertEqual(repeat.get("host_placement") or repeat["delivery_receipt"]["scope"], "current_turn")
                    host.assert_called_once()

    def test_a_rejected_route_leaves_the_same_letter_available_to_another_authorized_route(self):
        wire = relay._unpack(self.dest, *self.packed(communication_intent="request_action"))
        with patch("src.runtime.wake_worker.ensure", return_value="started"), \
                patch.object(relay.sessions, "notify", side_effect=[{"status": "requires_activation"},
                             {"ok": True, "status": "queued"}]) as host:
            first = relay._receive(self.dest, *wire)
            self.assertTrue(first["wake_recovery"]["scheduled"])
            second = relay._receive(self.dest, *wire, route="sqs")
            self.assertEqual(second["session_notification"]["delivery_receipt"]["scope"], "next_turn")
            self.assertEqual(host.call_count, 2)
            self.assertEqual(host.call_args_list[0].args[1]["id"], host.call_args_list[1].args[1]["id"])

    def test_wrong_local_notice_cannot_claim_a_legitimate_letters_gate(self):
        wire = relay._unpack(self.dest, *self.packed())
        messages.handle(self.dest.root, "deliver", self.letter)
        with patch.object(relay.sessions, "notify", return_value={"ok": True, "status": "queued"}) as host:
            with self.assertRaises(ValueError):
                relay.notify_local(self.dest.root, {**self.notice, "session": "different"})
            relay._receive(self.dest, *wire)
            host.assert_called_once()

    def test_public_manual_wake_can_proceed_after_a_concurrent_route_definitely_declines(self):
        from src.adapters import inprocess_cli
        entered, release = threading.Event(), threading.Event()
        wire = relay._unpack(self.dest, *self.packed(communication_intent="request_action"))
        def submit(_root, _notice):
            if not entered.is_set():
                entered.set()
                release.wait(10)
                return {"ok": False, "status": "requires_activation"}
            return {"ok": True, "status": "admitted", "admission_evidence": "portable_host_ack",
                    "host_placement": "current_turn"}
        manual = ["ai", "--client", self.b["client"], "--session", self.b["session"], self.notice["id"]]
        with ThreadPoolExecutor(1) as pool, patch.object(relay.sessions, "notify", side_effect=submit) as host, \
                patch("src.runtime.wake_worker.ensure", return_value="started"):
            first = pool.submit(relay._receive, self.dest, *wire)
            try:
                self.assertTrue(entered.wait(5))
                busy = inprocess_cli.invoke(manual, root=self.dest.root)
                self.assertTrue(busy["awaiting_native_result"])
            finally:
                release.set()
            self.assertEqual(first.result()["session_notification"]["status"], "requires_activation")
            self.assertEqual(inprocess_cli.invoke(manual, root=self.dest.root)["delivery_receipt"]["scope"], "current_turn")
            self.assertEqual(inprocess_cli.invoke(manual, root=self.dest.root)["delivery_receipt"]["scope"], "current_turn")
            self.assertEqual(relay._receive(self.dest, *wire)["session_notification"]["delivery_receipt"]["scope"],
                             "current_turn")
            self.assertEqual(host.call_count, 2)

    def test_explicit_queue_translates_to_native_option(self):
        args = relay._unpack(self.dest, *self.packed(recipient_endpoint={**self.b, "delivery": "queue"}))
        with patch.object(relay.sessions, "notify", return_value={"ok": True, "status": "queued"}) as spy:
            note = relay._receive(self.dest, *args)["session_notification"]
            self.assertTrue(spy.call_args.args[1]["force_queue"])
            self.assertEqual(note["delivery_receipt"]["scope"], "next_turn")

    def test_receipts_passive_and_unrecognized_correlations_do_not_wake(self):
        with patch.object(relay.sessions, "notify") as spy, patch.object(relay, "_permits_reply", return_value=False):
            receipt = {**self.letter, "id": "receipt", "kind": "receipt", "reply_to": "original"}
            args = relay._unpack(self.dest, *relay._packet(self.source, receipt, None))
            self.assertEqual(relay._receive(self.dest, *args)["session_notification"]["status"], "not_requested")
            args = relay._unpack(self.dest, *self.packed(kind="reply", reply_to="not-our-letter"))
            self.assertEqual(relay._receive(self.dest, *args)["session_notification"]["status"], "unverified_reply_origin")
            spy.assert_not_called()

    def test_requested_report_is_stable_authenticated_and_cannot_start_an_exchange(self):
        from src.runtime import outbox
        outbox.remember(self.source.root, self.letter, delivery_report=True)
        request = relay._unpack(self.dest, *relay._packet(self.source, self.letter, self.notice, delivery_report=True))
        with patch.object(relay.sessions, "notify", return_value={"ok": True, "status": "queued"}) as spy:
            received = relay._receive(self.dest, *request)
            report = received["_report"]
            self.assertEqual(report["id"], relay.report_id("alpha", self.letter["id"]))
            self.assertEqual(json.loads(report["text"]), {"schema": relay.REPORT_SCHEMA, "message_id": "id-1",
                             "inbox_status": "received", "session_status": "queued", "placement": "next_turn"})
            messages.handle(self.dest.root, "receipt", {"id": self.letter["id"], "reader_endpoint": self.b})
            repeated = relay._receive(self.dest, *request)
            self.assertEqual(repeated["_report"], report)
            self.assertEqual(repeated["session_notification"]["status"], "already_read")
            messages.handle(self.source.root, "deliver", report)
            self.assertEqual(outbox.status(self.source.root, "id-1", self.a)["status"], "awaiting_report")
            signed = relay._unpack(self.source, *relay._packet(self.dest, report, None))
            stored = relay._receive(self.source, *signed)
            self.assertEqual(stored["session_notification"]["status"], "not_requested")
            self.assertNotIn("_report", stored)
            self.assertEqual(spy.call_count, 1)
            status = outbox.status(self.source.root, "id-1", self.a)
            self.assertEqual(status["status"], "report_received")
            self.assertTrue(status["session_accepted"])
            with self.assertRaises(ValueError):
                relay._packet(self.dest, report, None, delivery_report=True)
        self.assertFalse(relay.valid_progress("requires_activation", "current_turn"))

    def test_inflight_duplicate_cannot_finalize_an_unknown_delivery_report(self):
        args = relay._unpack(self.dest, *relay._packet(self.source, self.letter, self.notice, delivery_report=True))
        started, proceed = threading.Event(), threading.Event()
        def native(root, notice):
            started.set()
            proceed.wait(5)
            return {"ok": True, "status": "queued"}
        with ThreadPoolExecutor(1) as pool, patch.object(relay.sessions, "notify", side_effect=native) as spy:
            first = pool.submit(relay._receive, self.dest, *args)
            try:
                self.assertTrue(started.wait(5))
                other = relay._receive(self.dest, *args)
                self.assertTrue(other["session_notification"]["awaiting_native_result"])
                self.assertNotIn("_report", other)
            finally:
                proceed.set()
            self.assertEqual(json.loads(first.result()["_report"]["text"])["session_status"], "queued")
            self.assertEqual(spy.call_count, 1)

    def test_follow_reuses_subscription_and_backs_off_on_disconnection(self):
        class EndTest(Exception):
            pass

        connections, events = [], []
        async def run(root, consume):
            connections.append(root)
            if len(connections) < 3:
                raise relay._RelayUnavailable("disconnected")
            return await consume(None, None)

        one = {"id": "a", "inbox_status": "received"}
        two = {"id": "b", "inbox_status": "duplicate"}
        with patch.object(relay, "_run", side_effect=run), patch.object(asyncio, "sleep") as sleeps, \
             patch.object(relay, "_consumer") as subscribe, \
             patch.object(relay, "_next", side_effect=[None, one, None, two, EndTest()]), self.assertRaises(EndTest):
            relay.follow(self.source.root, events.append)
        self.assertEqual(subscribe.await_count, 1)
        self.assertEqual([c.args[0] for c in sleeps.await_args_list], [1, 2])
        self.assertEqual([e["status"] for e in events], ["disconnected", "disconnected", "received", "duplicate"])

    def test_external_broker_must_use_tls(self):
        file = self.source.root / "config.json"
        data = json.loads(file.read_text())
        for url in ("nats://10.0.0.1", "nats://localhost", "tls://user:password@broker"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                data["session_relay"]["url"] = url
                file.write_text(json.dumps(data))
                relay._Settings(self.source.root)
        data["session_relay"]["url"] = "tls://broker.example"
        file.write_text(json.dumps(data))
        self.assertTrue(relay._Settings(self.source.root).options["tls_handshake_first"])


if __name__ == "__main__":
    unittest.main()
