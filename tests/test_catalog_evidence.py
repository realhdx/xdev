"""An exact host admission and a subsequent original-chat action are independent evidence."""

from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from src.adapters import caller_context, catalog_evidence as evidence, inprocess_cli, recipes
from src.runtime import messages


class CatalogEvidence(unittest.TestCase):
    client = "sample-chat"
    scope = "mcp.local-grant"
    baseline = "mcp.tools.v1"
    observed = "mcp." + "a" * 64

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.grant()

    def grant(self, name="desk", *other_names):
        (self.root / "config.json").write_text(json.dumps({
            "device": "sample-host", "session_host_catalogs": {
                key: {"argv": [sys.executable], "clients": [self.client]} for key in (name, *other_names)}
        }), encoding="utf-8")

    def endpoint(self, session):
        return {"device": "sample-host", "session": session, "client": self.client}

    def bind(self, session, instance="launch-1", catalog=None):
        address = {"client": self.client, "session": session}
        if instance is not None:
            address["host_instance"] = instance
        if catalog is not None:
            address["catalog"] = catalog
        return caller_context.bind({"xdev/session": address})

    def stage(self, mid="original", session="room-a"):
        ep = self.endpoint(session)
        notice = {**ep, "message_id": mid, "protocol": "xdev.receiver.v1",
                  "notice_id": "notice-" + mid, "mode": "send_now"}
        messages.handle(self.root, "deliver", {"from": "other", "to": ep["device"], "id": mid,
            "text": "fixture", "recipient_identity": ep, "recipient_endpoint": ep, "envelope_version": 2})
        token = evidence.begin(self.root, notice, scope=self.scope, baseline=self.baseline,
                               observed=self.observed, instance="launch-1", provider="desk")
        self.assertTrue(token)
        return token, notice, {**notice, "status": "accepted", "placement": "current_turn"}

    def decision(self, sid="room-a", scope=None):
        return recipes.decide(self.root, self.client, sid, scope=scope or self.scope,
                              baseline=self.baseline, observed=self.observed)

    def read_result(self, mid="original", sid="room-a"):
        return {"ok": True, **messages.handle(self.root, "receipt", {"id": mid, "reader_endpoint": self.endpoint(sid)})}

    def test_actual_cli_read_tied_to_current_host(self):
        # Exercise the public CLI through in-process integration, including --as and
        # the same linked letter being retried by the same real reader.
        for mid, sid in (("a", "room-a"), ("b", "room-a"), ("c", "room-b")):
            staged = self.stage(mid, sid)
            evidence.accept(self.root, *staged)
            self.assertNotEqual(self.decision(sid)["state"], "canonical")
            fake = inprocess_cli.invoke(["msg", "read", mid, "--as-client", self.client, "--as-session", sid],
                                        root=self.root)
            self.assertTrue(fake["ok"], fake)
            with self.bind(sid):
                checked = inprocess_cli.invoke(["msg", "read", mid], root=self.root)
                self.assertTrue(checked["ok"], checked)
                inprocess_cli.invoke(["msg", "read", mid], root=self.root)
            self.assertEqual(self.decision(sid)["state"], "canonical" if mid == "c" else "candidate")
        self.assertEqual(self.decision(scope="mcp.other-grant")["state"], "unmatched")

    def test_read_before_ack_unknown_wrong_scope_wrong_instance_and_historical_read(self):
        token, notice, ack = self.stage()
        exact = self.read_result()
        with self.bind("wrong-room"):
            self.assertIsNone(evidence.read(self.root, exact))
        with self.bind("room-a"):
            self.assertIsNone(evidence.read(self.root, {**exact, "id": "wrong"}))
        for bad in ({**ack, "notice_id": "another"}, {**ack, "status": "unknown"}, {**ack, "placement": "next_turn"}):
            evidence.accept(self.root, token, notice, bad)
        with self.bind("room-a"):
            self.assertIsNone(evidence.read(self.root, exact))    # recorded now; admission still pending
        self.assertEqual(self.decision()["state"], "unmatched")
        evidence.accept(self.root, "different-attempt", notice, ack)
        self.grant("replaced")
        self.assertIsNone(evidence.accept(self.root, token, notice, ack))
        self.assertEqual(self.decision()["state"], "unmatched")
        self.grant()
        self.assertEqual(evidence.accept(self.root, token, notice, ack)["state"], "candidate")
        with self.bind("room-a"):
            self.assertIsNone(evidence.read(self.root, exact))

    def test_reply_requires_substantive_link_and_inbox_copy_and_exact_chat(self):
        token, notice, ack = self.stage()
        ep = self.endpoint("room-a")
        evidence.accept(self.root, token, notice, ack)
        def result(kind="reply", link="original"):
            return {"id": "answer", "inbox_delivery": {"ok": True, "status": "received",
                    "message": {"id": "answer", "kind": kind, "reply_to": link, "sender_endpoint": ep}}}
        with self.bind("room-a"):
            for bad in (result("receipt"), result(link="unrelated"), {"id": "answer", "status": "queued"}):
                self.assertIsNone(evidence.reply(self.root, "original", ep, bad, ep))
            self.assertIsNone(evidence.reply(self.root, "original", ep, result(), self.endpoint("wrong")))
            self.assertEqual(evidence.reply(self.root, "original", ep, result(), ep)["state"], "candidate")

    def test_real_linked_reply_action_without_first_marking_read(self):
        ep = self.endpoint("room-a")
        author = {**ep, "client": "writing", "session": "requester"}
        return_to = {"device": ep["device"], "channel": "tool_result", "request_id": "question"}
        messages.handle(self.root, "deliver", {
            "from": ep["device"], "to": ep["device"], "id": "question", "text": "Which?",
            "envelope_version": 2, "recipient_identity": ep, "recipient_endpoint": ep,
            "sender_endpoint": author, "reply_endpoint": return_to,
        })
        notice = {**ep, "protocol": "xdev.receiver.v1", "notice_id": "wake-question", "message_id": "question",
                  "mode": "send_now"}
        token = evidence.begin(self.root, notice, scope=self.scope, baseline=self.baseline,
                               observed=self.observed, instance="launch-1", provider="desk")
        evidence.accept(self.root, token, notice, {**notice, "status": "accepted", "placement": "current_turn"})
        with self.bind("room-a"):
            reply = inprocess_cli.invoke(["msg", "reply", "question", "--text", "This one", "--one-way"], root=self.root)
        self.assertEqual(reply.get("inbox_status"), "received", reply)
        self.assertIsNone(messages.handle(self.root, "wait", {"id": "question", "timeout": 0})["message"]["read_at"])
        self.assertEqual(self.decision()["state"], "candidate")

    def test_only_verified_catalog_outcome_is_kept_on_unknown_or_precall_failure(self):
        from src.adapters import host_catalog, portable

        intended = self.endpoint("room-a")
        item = {"recipient_identity": intended, "from": "other"}
        contract = {"template": self.baseline, "scope": self.scope, "observed": self.observed}
        for mid, reply in (
                ("external", {"status": "unknown", "adapter_contract": contract, "reason": "contract_retired"}),
                ("uncertain", host_catalog.CatalogAck(status="unknown", reason="submit_ack_unverified", adapter_contract=contract)),
                ("retired", host_catalog.CatalogAck(status="requires_activation", reason="contract_retired", adapter_contract=contract))):
            with self.subTest(mid=mid), patch.object(portable, "_dispatch", return_value=reply) as dispatch:
                send = lambda: portable.submit(self.root, self.client, "room-a", item, mid, queue=False)
                first = send()
                self.assertEqual(first.get("adapter_contract"), None if mid == "external" else contract)
                self.assertEqual(first.get("catalog_reason"), None if mid == "external" else reply["reason"])
                self.assertFalse(first["ok"])
                if mid != "retired":
                    repeat = send()
                    self.assertEqual(repeat.get("adapter_contract"), first.get("adapter_contract"))
                    self.assertEqual(repeat.get("catalog_reason"), first.get("catalog_reason"))
                    self.assertEqual(dispatch.call_count, 1)

    def test_two_catalogs_same_chat_and_instance_need_named_slot_and_missing_instance_can_still_read(self):
        self.grant("desk", "studio")
        evidence.accept(self.root, *self.stage())
        for instance, catalog in ((None, None), ("other-instance", "desk"),
                                  ("launch-1", "studio"), ("launch-1", None), ("launch-1", "unregistered")):
            with self.subTest(instance=instance, catalog=catalog), self.bind("room-a", instance, catalog):
                self.assertNotIn("host_instance", caller_context.current())
                result = inprocess_cli.invoke(["msg", "read", "original"], root=self.root)
                self.assertEqual(result["status"], "read")
                self.assertEqual(self.decision()["state"], "unmatched")
        with self.bind("room-a", "launch-1", "desk"):
            first = inprocess_cli.invoke(["msg", "read", "original"], root=self.root)
            self.assertNotIn("launch-1", json.dumps(first))
        self.assertEqual(self.decision()["state"], "candidate")

    def test_concurrent_reads_do_not_multiply_and_table_failure_does_not_break_mail(self):
        trial = self.stage()
        evidence.accept(self.root, *trial)
        receipt = self.read_result()
        def consume(_):
            with self.bind("room-a"):
                return evidence.read(self.root, receipt)
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(consume, range(12)))
        self.assertEqual(self.decision()["state"], "candidate")
        with self.bind("room-a"), patch.object(evidence, "_path", side_effect=OSError("unavailable")):
            self.assertIsNone(evidence.read(self.root, receipt))

    @unittest.skipUnless(importlib.util.find_spec("mcp"), "optional MCP SDK required for this host")
    def test_mcp_discovery_to_admission_then_original_read_in_fresh_process(self):
        if __package__:
            from .test_host_discovery import Discover
        else:
            from test_host_discovery import Discover

        fixture = Discover()
        fixture.root, fixture.log = self.root, self.root / "calls.jsonl"
        fixture.client, fixture.sid = self.client, "group/42"
        fixture.configure({"authorized": fixture.mcp("alpha")})
        receipt = fixture.deliver("fresh-read")
        self.assertEqual(receipt["status"], "admitted", receipt)
        contract = receipt["adapter_contract"]
        self.assertEqual(fixture.deliver("fresh-read")["adapter_contract"], contract)
        recipe = {key: contract[key] for key in ("scope", "observed", "baseline")}
        self.assertEqual(recipes.decide(self.root, self.client, fixture.sid, **recipe)["state"], "unmatched")
        # A new process has only the installed code, persisted local grant and inbox, and
        # its per-call host identity. No learned state is transferred through a Python object.
        code = """from pathlib import Path
import sys
from src.adapters import caller_context, inprocess_cli
with caller_context.bind({'xdev/session': {'client': sys.argv[2], 'session': sys.argv[3], 'host_instance': 'host-a'}}):
    result = inprocess_cli.invoke(['msg','read','fresh-read'],root=Path(sys.argv[1]))
    assert result['ok'] and result['status'] == 'read'
"""
        subprocess.run([sys.executable, "-B", "-c", code, str(self.root), self.client, fixture.sid],
                       cwd=Path(__file__).resolve().parents[1], check=True, timeout=20)
        self.assertEqual(recipes.decide(self.root, self.client, fixture.sid, **recipe)["state"], "candidate")
        self.assertEqual(sum(op == "send" for op, _ in fixture.commands()), 1)
