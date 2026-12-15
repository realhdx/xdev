"""Original-chat self checks at the CLI and MCP entry points, inside an isolated device."""
import asyncio
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from src.adapters import antigravity, caller_context, host_catalog, inprocess_cli, mcp_stdio
from src.cli import main


CHAT = "72cf71e8-f698-4a00-99c9-8d9c38c82180"
OTHER = "c4bcbbf4-5db7-4435-953a-faa04ce707f1"


class ReadinessTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = {"device": "orchard", "peers": {"mill": {"mail_transport": "relay"}}}
        self.configure()
        self.endpoint = {"device": "orchard", "client": "antigravity", "session": CHAT}

    def configure(self):
        (self.root / "config.json").write_text(json.dumps(self.config), encoding="utf-8")

    def run_cli(self, *args):
        return inprocess_cli.invoke(list(args), root=self.root)

    def test_sender_and_peer_have_separate_evidence_without_duplicate_probes(self):
        state = self.root / "state"
        state.mkdir()
        (state / "wake-recovery.sqlite3").touch()
        with caller_context.bind_dsh("session-" + CHAT), patch("src.adapters.dsh.readiness", return_value={
                "state": "not_ready", "status": "requires_receiver_binding", "error_code": "DSH_SESSION_NOT_BOUND",
        }) as probe, patch("src.runtime.wake_worker.resume") as resume:
            device = self.run_cli("who")
            owner = self.run_cli("msg", "whoami")
            resume.assert_not_called()
            (state / "wake-recovery.sqlite3").unlink()
            peer = {"status": "observed", "host_state": "busy", "source": "local_host"}
            with patch("src.cli.contact.observe", return_value=peer) as observe, patch(
                    "src.runtime.session_relay.publish", return_value={"ok": True, "status": "broker_acknowledged"}):
                sent = self.run_cli("msg", "send", "--to", "mill", "--client", "reader", "--session", "review",
                                    "--subject", "Check", "--text", "Test", "--id", "callback-check")
            self.assertTrue(sent["ok"])
            self.assertEqual(sent["preflight"], peer)
            self.assertEqual(probe.call_count, 2)  # who and whoami share one passive observation.
            self.assertEqual(observe.call_count, 1)
        actual = owner["receiver_check"]
        self.assertEqual(device["receiver_check"], {k: actual[k] for k in ("side", "stage", "observation", "check_args")})
        self.assertEqual(sent["receiver_check"], actual)
        self.assertEqual(actual["side"], "local")
        self.assertEqual(actual["check_args"], ["ai", "--check", "--client", "dsh", "--session", "session-" + CHAT])
        self.assertNotIn("drift_diff", json.dumps(actual))
        self.assertNotIn(str(self.root), json.dumps(actual))
        self.assertNotIn("preflight", device)
        self.assertNotIn("receiver_check", self.run_cli("who"))

    def test_healthy_receiver_and_unknown_capability_stay_quiet(self):
        for detail in ({"state": "ready"}, {"state": "unknown", "reason": "no_read_only_probe"}):
            with self.subTest(detail=detail), patch("src.adapters.sessions.readiness", return_value=detail), \
                    caller_context.bind_dsh("session-" + CHAT):
                self.assertNotIn("receiver_check", self.run_cli("who"))
                self.assertNotIn("receiver_check", self.run_cli("msg", "whoami"))
        remote = {**self.endpoint, "device": "mill"}
        with patch("src.adapters.sessions.readiness") as probe:
            self.assertNotIn("receiver_check", main._return_view(self.root, remote))
            self.assertNotIn("receiver_check", main._return_view(self.root, None))
            probe.assert_not_called()

    def test_catalog_only_address_never_starts_catalog_or_claims_readiness(self):
        self.config["session_host_catalogs"] = {"allowed": {"clients": ["editor"], "argv": [sys.executable]}}
        self.configure()
        with patch.object(host_catalog, "discover", side_effect=AssertionError("unexpected catalog launch")), \
                caller_context.bind({"xdev/session": {"client": "editor", "session": CHAT}}):
            self.assertEqual(self.run_cli("msg", "whoami")["return_session_status"], "address_only")
        self.config["session_receivers"] = {"editor": {CHAT: {"argv": [sys.executable]}}}
        self.configure()
        with caller_context.bind({"xdev/session": {"client": "editor", "session": CHAT}}):
            self.assertEqual(self.run_cli("msg", "whoami")["return_session_status"], "host_resolves_on_delivery")

    def test_exact_sidecar_inspection_rejects_sibling_timeout_and_unverified_shape(self):
        def call(binding, payload, *, timeout):
            self.assertEqual(payload, {"op": "inspect", "session": CHAT, "readiness": True})
            self.assertEqual(timeout, 1.8)
            return antigravity._handle(self.root, self.root / "host", [CHAT], payload)

        def metadata(root_id):
            return {"response": {"conversationMetadata": {"metadata": {
                    "rootConversationId": root_id, "parentConversationId": "", "nestingDepth": 0, "projectId": "p"}}}}

        with patch.object(antigravity, "_binding", return_value={"authorized": True}), \
                patch.object(antigravity, "_request", side_effect=call):
            for root_id, expected in ((CHAT, "receiver_registered"), (OTHER, "binding_unverified")):
                with self.subTest(root_id=root_id), patch.object(antigravity, "_native", return_value=metadata(root_id)) as native:
                    observed = main._return_view(self.root, self.endpoint)
                    self.assertEqual(observed["return_session_status"], expected)
                    self.assertIsNone(observed["bidirectional_ready"])
                    self.assertEqual("receiver_check" in observed, root_id != CHAT)
                    native.assert_called_once_with(self.root / "host", "get-conversation-metadata", CHAT, timeout=1.5)
            with patch.object(antigravity, "_request", side_effect=TimeoutError("private path")):
                slow = main._return_view(self.root, self.endpoint)
            self.assertEqual(slow["return_session_status"], "binding_unverified")
            self.assertNotIn("private path", json.dumps(slow))

    def test_missing_and_damaged_sidecar_grants_stay_distinct_and_read_only(self):
        with patch.object(antigravity, "_request", side_effect=AssertionError("unexpected IPC")):
            absent = main._return_view(self.root, self.endpoint)
            self.assertEqual(absent["return_session_status"], "requires_activation")
            self.assertFalse((self.root / "state").exists())
            directory = self.root / "state/antigravity-native"
            directory.mkdir(parents=True)
            (directory / "binding.json").write_text("damaged", encoding="utf-8")
            damaged = main._return_view(self.root, self.endpoint)
        self.assertEqual(damaged["return_session_status"], "binding_unverified")
        self.assertEqual(damaged["receiver_check"]["observations"]["host_version"], "unobserved")
        self.assertNotIn("damaged", json.dumps(damaged))

    def test_mcp_who_observes_only_the_exact_callers_metadata_without_registering_it(self):
        tool_map = {}

        def tool(**kwargs):
            def record(fn):
                tool_map[fn.__name__] = fn
                return fn
            return record

        sdk = SimpleNamespace(FastMCP=lambda *a, **k: SimpleNamespace(tool=tool, run=lambda **k: None), Context=object)
        with patch.dict(sys.modules, {"mcp.server.fastmcp": sdk}), patch.object(inprocess_cli, "runtime_metadata", return_value={}):
            mcp_stdio.run()
        async def dispatch(argv, timeout):
            return self.run_cli(*argv)
        ctx = SimpleNamespace(request_context=SimpleNamespace(meta={"xdev/session": {"client": "editor", "session": CHAT}}))
        with patch.object(mcp_stdio, "_dispatch", new=dispatch), patch.object(mcp_stdio, "_tool_result", side_effect=lambda x: x), \
                patch.object(main, "_register_caller") as register:
            found = asyncio.run(tool_map["xdev_who"]("local", ctx))
            unknown = asyncio.run(tool_map["xdev_who"]("local"))
            register.assert_not_called()
        self.assertEqual(found["receiver_check"]["check_args"][-1], CHAT)
        self.assertNotIn("receiver_check", unknown)


if __name__ == "__main__":
    unittest.main()
