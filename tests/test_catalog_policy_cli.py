"""Exercise local template rechecks through the normal CLI without a daily profile."""

import importlib.util
import json
import unittest
from unittest.mock import patch

from src.adapters import caller_context, inprocess_cli
from src.cli import main
from src.runtime import messages
import test_host_discovery as discovery


class CatalogPolicyCLI(unittest.TestCase):
    def setUp(self):
        self.host = discovery.Discover()
        self.host.setUp()
        self.addCleanup(self.host.doCleanups)
        self.binding = self.host.mcp("beta")
        self.bind_catalog()
        endpoint = {"device": "local-workPC", "client": self.host.client, "session": self.host.sid,
                    "delivery": "queue"}
        messages.handle(self.host.root, "deliver", {"envelope_version": 2, "from": "sender",
                        "to": endpoint["device"], "text": "sample", "id": "original",
                        "recipient_endpoint": endpoint, "recipient_identity": messages.normalize_participant(endpoint)})

    def bind_catalog(self, **others):
        self.host.configure({"local-app": self.binding, **others})

    def cli(self, policy):
        with patch.object(main, "_emit", side_effect=lambda result: result):
            return main._parse_and_run(self.host.root, ["ai", "--client", self.host.client, "--session",
                                       self.host.sid, "--recipe-policy", policy, "--", "original"])

    def test_unknown_or_multiple_grants_cannot_be_permanently_promoted(self):
        self.assertEqual(self.cli("permanent")["status"], "catalog_evidence_required")
        self.bind_catalog(second=self.binding)
        self.assertEqual(self.cli("candidate")["status"], "catalog_grant_not_unique")
        self.assertEqual(self.host.commands(), [])

    @unittest.skipUnless(importlib.util.find_spec("mcp"), "optional MCP SDK required")
    def test_same_letter_from_repaired_mapping_to_read_and_local_preference(self):
        self.binding["roles"]["submit"]["tool"] = "outdated_delivery"
        self.bind_catalog()
        stopped = self.cli("candidate")
        self.assertFalse(stopped["ok"])
        self.assertEqual(stopped["catalog_reason"], "mapped_tool_absent", stopped)
        self.assertFalse(stopped["submitted"])
        self.assertEqual(self.host.commands(), [])
        self.binding["roles"]["submit"]["tool"] = "enqueue_to_room"
        self.bind_catalog()
        receipt = self.cli("candidate")
        self.assertEqual(receipt["delivery_receipt"]["scope"], "next_turn", receipt)
        self.assertNotIn("fingerprint", json.dumps(receipt))
        self.assertEqual(self.cli("permanent")["status"], "catalog_evidence_required")
        self.cli("candidate")
        self.assertEqual(sum(op == "send" for op, _ in self.host.commands()), 1)
        with caller_context.bind({"xdev/session": {"client": self.host.client, "session": self.host.sid,
                                                   "host_instance": "host-b"}}):
            read = inprocess_cli.invoke(["msg", "read", "original"], root=self.host.root)
        self.assertEqual(read["status"], "read", read)
        plain = inprocess_cli.invoke(["ai", "--client", self.host.client, "--session", self.host.sid,
                                      "--queue", "--", "original"], root=self.host.root)
        self.assertTrue(plain["ok"], plain)
        self.assertEqual(plain["delivery"]["state"], "read")
        self.assertEqual(self.cli("candidate")["status"], "already_read")
        self.assertEqual(self.cli("temporary")["recipe"]["state"], "temporary")
        self.assertEqual(sum(op == "send" for op, _ in self.host.commands()), 1)

    def test_public_contract_omits_private_scope_and_untrusted_version(self):
        native = {"adapter_contract": {"template": "mcp.tools.v1", "scope": "local-grant",
                  "fingerprint": "private", "observed": "private", "server_version": "private",
                  "mapping_source": "local_mapping", "revalidated": True}}
        self.assertEqual(main._public_native_receipt(native)["adapter_contract"], {
                         "template": "mcp.tools.v1", "mapping_source": "local_mapping", "revalidated": True})
