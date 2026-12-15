"""Exercise a changing public tool catalog through the normal inbox and wake path."""

import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from src.adapters import host_catalog, mcp_catalog, recipes, sessions
from src.runtime import messages


@unittest.skipUnless(importlib.util.find_spec("mcp"), "optional official MCP package required")
class CatalogEvolution(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.client = "future-studio"
        self.sid = "chat-7"
        fixture = Path(__file__).with_name("catalog_evolution_fixture.py").resolve()
        self.binding = {"type": "mcp-stdio", "argv": [sys.executable, str(fixture), str(self.root)],
                        "client": self.client, "server_name": "Future Studio", "accept_declared_roles": True}
        self.configure({"approved": self.binding})
        self.revision("1")

    def configure(self, catalogs):
        (self.root / "config.json").write_text(json.dumps({"device": "here", "session_host_catalogs": catalogs}))

    def revision(self, number, **options):
        (self.root / "revision.json").write_text(json.dumps({"revision": number, **options}))

    def sends(self):
        path = self.root / "trace.jsonl"
        records = map(json.loads, path.read_text(encoding="utf-8").splitlines()) if path.exists() else []
        return [record for record in records if record[0] == "submit"]

    def deliver(self, mid):
        ep = {"device": "here", "client": self.client, "session": self.sid}
        messages.handle(self.root, "deliver", {"id": mid, "from": "other", "to": "here", "subject": "test",
                                              "text": "mailbox-only material", "recipient_identity": ep,
                                              "recipient_endpoint": ep})
        return sessions.submit(self.root, mid, self.sid, self.client)

    def test_revalidate_changed_roles_and_fields_before_single_original_letter_write(self):
        discover = host_catalog.discover
        catalog = discover(self.root, self.client)[0]["providers"][0]["clients"][self.client]["adapter_contract"]
        self.assertEqual(catalog["mapping_source"], "provider_declared")
        self.assertEqual(catalog["server_version"], "1.0")
        self.assertNotIn(str(self.root), str(catalog))
        self.assertEqual(self.sends(), [])
        observed = []
        submit = host_catalog.submit

        def updated(root, route, notice):
            self.revision("2")
            ack = submit(root, route, notice)
            observed.append(ack)
            return ack

        with patch.object(host_catalog, "submit", side_effect=updated):
            first = self.deliver("same-letter")
            self.assertEqual(first["status"], "admitted", first)
            duplicate = self.deliver("same-letter")
            self.assertEqual(duplicate["status"], "already_admitted")
            self.assertEqual(first["adapter_contract"], duplicate["adapter_contract"])
        self.assertEqual(len(observed), 1)
        self.assertIsInstance(observed[0], host_catalog.CatalogAck)
        changed = observed[0]["adapter_contract"]
        self.assertTrue(changed["revalidated"])
        self.assertEqual(changed["previous_fingerprint"], catalog["fingerprint"])
        self.assertNotEqual(changed["observed"], catalog["observed"])
        self.assertEqual(changed["scope"], catalog["scope"])
        [[_, name, args]] = self.sends()
        self.assertEqual((name, args["room2"], args["letter2"], args["envelope2"]),
                         ("submit2", self.sid, "same-letter", first["notice_id"]))
        self.assertNotIn("mailbox-only", str(args))

    def test_change_to_placement_identity_or_grant_never_writes(self):
        _, route = host_catalog.discover(self.root, self.client, self.sid)
        notice = {"mode": "send_now"}
        self.revision("2", placements=["next_turn"])
        ack = host_catalog.submit(self.root, route, notice)
        self.assertEqual(ack["status"], "placement_unavailable", ack)
        self.revision("2", instance="different-instance")
        ack = host_catalog.submit(self.root, route, notice)
        self.assertEqual(ack["reason"], "original_host_changed_before_submit", ack)
        self.configure({})
        ack = host_catalog.submit(self.root, route, notice)
        self.assertEqual(ack["reason"], "catalog_grant_changed_before_submit", ack)
        self.assertEqual(self.sends(), [])

    def test_mismatched_ack_followed_by_upgrade_never_reposts(self):
        self.revision("1", ack="next_turn")
        first = self.deliver("unknown-receipt")
        self.assertEqual(first["status"], "unknown", first)
        self.revision("2")
        self.assertTrue(self.deliver("unknown-receipt")["duplicate"])
        self.assertEqual(len(self.sends()), 1)

    def test_incompatible_typed_ack_schema_is_discovered_without_writing(self):
        self.revision("2", bad_output=True)
        probe = host_catalog.discover(self.root, self.client, self.sid)[0]
        self.assertEqual(probe["providers"][0]["clients"][self.client]["reason"], "output_schema_mismatch")
        result = self.deliver("known-incompatible")
        self.assertEqual(result["status"], "requires_receiver_binding", result)
        self.assertEqual(result["catalog_reason"], "output_schema_mismatch")
        self.assertFalse(result["submitted"])
        self.assertEqual(self.sends(), [])

        # Binding repair also applies if the provider changes after the first discovery.
        self.revision("1")
        discover = host_catalog.discover
        def change_after_resolve(*args, **kwargs):
            found = discover(*args, **kwargs)
            self.revision("2", bad_output=True)
            return found

        with patch.object(host_catalog, "discover", side_effect=change_after_resolve):
            before_write = self.deliver("same-after-repair")
        self.assertEqual(before_write["status"], "requires_receiver_binding", before_write)
        self.assertEqual(before_write["catalog_reason"], "output_schema_mismatch")
        self.assertFalse(before_write["submitted"])
        self.assertEqual(self.sends(), [])
        self.revision("3")
        self.assertEqual(self.deliver("same-after-repair")["status"], "admitted")
        self.assertEqual(len(self.sends()), 1)

    def test_only_locally_granted_placement_is_used_when_host_adds_modes(self):
        self.configure({"approved": {**self.binding, "placements": ["current_turn"]}})
        self.revision("2", placements=["next_turn", "current_turn"])
        info, route = host_catalog.discover(self.root, self.client, self.sid)
        self.assertEqual(route["placements"], ["current_turn"], info)
        self.assertEqual(host_catalog.submit(self.root, route, {"mode": "queue"})["status"], "placement_unavailable")
        self.assertEqual(self.deliver("within-grant")["status"], "admitted")
        self.assertEqual(len(self.sends()), 1)

    def test_grant_removed_during_final_probe_prevents_submit(self):
        def revoke(*args, **kwargs):
            self.configure({})
            return {"state": "unmatched"}

        with patch.object(recipes, "decide", side_effect=revoke):
            result = self.deliver("revoked")
        self.assertEqual(result["status"], "requires_activation", result)
        self.assertEqual(self.sends(), [])

    def test_retired_recipe_and_unavailable_policy_stop_before_write(self):
        for state in ({"state": "retired"}, {"recipe_state": "history_unavailable"}):
            with patch.object(recipes, "decide", return_value=state):
                result = self.deliver("policy-hold")
                self.assertEqual(result["status"], "requires_activation", result)
        self.assertEqual(self.sends(), [])

    def test_all_declared_ack_branches_exclude_exact_admission(self):
        self.revision("1", incompatible_branches=True)
        result = self.deliver("prewrite-enum")
        self.assertEqual(result["status"], "requires_activation", result)
        self.assertEqual(self.sends(), [])

    def test_closed_output_schema_and_partial_open_union(self):
        roles = {"accepted": "ack"}
        expected = {"accepted": True}
        closed = {"type": "object", "properties": {"other": {"type": "boolean"}}, "additionalProperties": False}
        self.assertFalse(mcp_catalog._can_report(closed, roles, expected))
        self.assertTrue(mcp_catalog._can_report({"anyOf": [closed, {"type": ["null", "object"]}]}, roles, expected))
