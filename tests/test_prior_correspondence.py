import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.adapters import caller_context, inprocess_cli, sessions
from src.runtime import mail_contact, mail_control


class PriorCorrespondenceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "config.json").write_text(json.dumps({"device": "alpha", "peers": {"beta": {"ssh": "alias"}}}))
        self.enterContext(patch.object(sessions, "discover", return_value={"status": "unknown"}))
        self.enterContext(patch.object(sessions, "notify", return_value={
            "ok": True, "status": "queued_not_current", "delivery_receipt": {"scope": "next_turn"}}))
        self.target = ["--to", "alpha", "--client", "review", "--session", "desk"]

    def cli(self, client, session, *args):
        with caller_context.bind({"xdev/session": {"client": client, "session": session}} if client else None):
            return inprocess_cli.invoke(["msg", *args], root=self.root)

    def send(self, identifier, session="one", *, target=None):
        sent = self.cli("writer", session, "send", "--id", identifier, "--text", "private draft",
                        "--queue", "--return-client", "writer", "--return-session", session, "--return-queue",
                        *(target or self.target))
        self.assertIn(sent.get("inbox_status"), {"received", "duplicate"}, sent)
        return sent

    def age_letter(self, *identifiers, seconds=130):
        past = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat(timespec="milliseconds")
        with closing(mail_contact.database(self.root)) as db, db:
            for ident in identifiers:
                db.execute("UPDATE dispatches SET issued=? WHERE id=?", (past, ident))

    def hint(self, session="one", *, target=None):
        result = self.cli("writer", session, "preflight", *(target or self.target))
        return result["preflight"].get("prior_correspondence")

    def test_cli_preflight_send_retry_recall_and_read(self):
        self.assertNotIn("prior_correspondence", self.send("first")["preflight"])
        self.assertNotIn("prior_correspondence", self.send("second")["preflight"])
        self.age_letter("first")
        self.assertEqual(set(self.hint()["sample_ids"]), {"first", "second"})
        self.assertNotIn("prior_correspondence", self.send("first")["preflight"])
        third = self.send("third")
        self.assertEqual(set(third["preflight"]["prior_correspondence"]["sample_ids"]), {"first", "second"})
        self.assertTrue(self.cli("review", "desk", "read", "second")["ok"])
        self.assertEqual(set(self.hint()["sample_ids"]), {"first", "third"})
        self.assertEqual(self.cli("writer", "one", "recall", "first")["status"], "recalled")
        self.assertIsNone(self.hint())

    def test_cli_reply_uses_reverse_pair_and_closes_only_its_parent(self):
        self.send("in-a")
        self.send("in-b")
        def answer(parent, identifier):
            result = self.cli("review", "desk", "reply", parent, "--id", identifier, "--text", "checked", "--queue")
            self.assertEqual(result.get("inbox_status"), "received", result)
            return result

        for identifier in ("back-a", "back-b"):
            result = self.cli("review", "desk", "send", "--id", identifier, "--text", "earlier review",
                              "--to", "alpha", "--client", "writer", "--session", "one", "--queue",
                              "--return-client", "review", "--return-session", "desk", "--return-queue")
            self.assertEqual(result.get("inbox_status"), "received", result)
        self.age_letter("back-a")
        reply = answer("in-a", "substantive")
        self.assertEqual(set(reply["preflight"]["prior_correspondence"]["sample_ids"]), {"back-a", "back-b"})
        self.assertIsNone(self.hint())

    def test_parallel_pairs_profile_and_untrusted_identity(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(lambda who: [self.send(who + n, who) for n in ("-1", "-2")], who)
                    for who in ("one", "other")]
            for job in jobs:
                job.result()
        self.age_letter("one-1", "other-1")
        for who in ("one", "other"):
            self.assertEqual(set(self.hint(who)["sample_ids"]), {who + "-1", who + "-2"})
        self.assertIsNone(self.hint(target=["--to", "alpha", "--client", "review", "--session", "neighbor"]))
        forged = self.cli(None, None, "preflight", *self.target, "--as-client", "writer", "--as-session", "one")
        self.assertNotIn("prior_correspondence", forged["preflight"])
        codex = ["--to", "alpha", "--client", "codex", "--session", "00000000-0000-4000-8000-000000000011"]
        for n in ("p1", "p2"):
            self.send(n, target=[*codex, "--codex-home", str(self.root / "profile-a")])
        self.age_letter("p1")
        self.assertEqual(set(self.hint(target=[*codex, "--profile", str(self.root / "profile-a")])["sample_ids"]), {"p1", "p2"})
        self.assertIsNone(self.hint(target=[*codex, "--profile", str(self.root / "profile-b")]))
        self.assertIsNone(self.hint(target=codex))

    def test_remote_ledger_is_local_only_and_fails_closed_on_legacy(self):
        actor = {"device": "alpha", "client": "writer", "session": "one"}
        target = {"device": "beta", "client": "review", "session": "desk"}
        def record(identifier, kind="message", status="submission_unconfirmed", source="mcp_metadata"):
            env = {"id": identifier, "to": "beta", "sender_endpoint": actor, "recipient_identity": target,
                   "sender_identity_source": source, "kind": kind}
            mail_contact.before_send(self.root, env, None)
            mail_contact.after_send(self.root, identifier, {"transport": "direct", "status": status})
        record("real-a")
        record("receipt", "receipt")
        record("never", status="no_route_available")
        record("explicit", source="explicit")
        record("old")
        with closing(mail_contact.database(self.root)) as db, db:
            db.execute("DELETE FROM prior_chat_letters WHERE id='old'")
        record("old")
        record("real-b")
        self.age_letter("real-a")
        with patch("src.runtime.mail_control_ssh.call", return_value={"ok": False}) as normal_probe:
            hint = self.hint(target=["--to", "beta", "--client", "review", "--session", "desk", "--transport", "direct"])
            normal_probe.assert_called_once()
        self.assertEqual(set(hint["sample_ids"]), {"real-a", "real-b"})
        self.assertNotIn("unread", json.dumps(hint))
        self.assertIsNone(self.hint())
        read = {"ok": True, "id": "real-a", "scope": "recipient_mailbox", "read_at": mail_contact.now(), "read_scope": "session"}
        mail_contact.confirmed_delivery(self.root, "real-a", actor, target, read, None)
        self.assertIsNone(mail_contact.prior_contact_hint(self.root, actor, target, actor_source="mcp_metadata"))

    def test_cached_peer_withdrawal_and_profile_provenance(self):
        actor = {"device": "alpha", "client": "codex", "session": "00000000-0000-4000-8000-000000000041"}
        peer = {"device": "beta", "client": "review", "session": "desk"}
        profile_actor = {**actor, "codex_home": str(self.root / "explicit-profile")}
        for sender, prefix in ((actor, "default"), (profile_actor, "profile")):
            for suffix in ("-1", "-2"):
                identifier = prefix + suffix
                mail_contact.before_send(self.root, {"id": identifier, "to": "beta", "sender_endpoint": sender,
                                         "recipient_identity": peer, "sender_identity_source": "mcp_metadata"}, None)
                mail_contact.after_send(self.root, identifier, {"status": "broker_acknowledged"})
        self.age_letter("default-1", "profile-1")
        def hint(sender):
            return mail_contact.prior_contact_hint(self.root, sender, peer, actor_source="mcp_metadata")
        self.assertEqual(set(hint(actor)["sample_ids"]), {"default-1", "default-2"})
        self.assertNotIn("sample_ids", hint(profile_actor))
        self.assertIsNone(hint({**actor, "codex_home": str(self.root / "other-profile")}))
        # Same on-disk observation that the verified peer-control receiver persists asynchronously.
        evidence = {"id": "default-1", "ok": True, "scope": "recipient_mailbox", "withdrawn_at": mail_contact.now()}
        with closing(mail_control.db_open(self.root)) as db, db:
            db.execute("INSERT INTO requests(request,scope,peer,letter_id,created,result) VALUES(?,?,?,?,?,?)",
                       ("request", "scope", "beta", "default-1", 1, json.dumps(evidence)))
        self.assertIsNone(hint(actor))
        self.assertNotIn("sample_ids", hint(profile_actor))

    def test_env_only_cli_cannot_obtain_ids_available_to_the_bound_host_chat(self):
        session = "00000000-0000-4000-8000-000000000031"
        for identifier in ("cli-1", "cli-2"):
            with caller_context.bind({"threadId": session}):
                result = inprocess_cli.invoke(["msg", "send", "--id", identifier, "--text", "draft", "--queue",
                                               "--one-way", *self.target], root=self.root)
            self.assertEqual(result.get("inbox_status"), "received", result)
        self.age_letter("cli-1")
        env = {**os.environ, "XDEV_HOME": str(self.root), "CODEX_THREAD_ID": session}
        args = [sys.executable, "-B", "-m", "src.cli.main", "msg", "preflight", *self.target]
        def preflight(env, *extra):
            checked = subprocess.run([*args, *extra], cwd=Path(__file__).resolve().parents[1],
                                     env=env, capture_output=True, encoding="utf-8", check=True, timeout=15)
            return json.loads(checked.stdout)["preflight"]
        with caller_context.bind({"threadId": session}):
            trusted = inprocess_cli.invoke(["msg", "preflight", *self.target], root=self.root)
        self.assertEqual(set(trusted["preflight"]["prior_correspondence"]["sample_ids"]), {"cli-1", "cli-2"})
        self.assertNotIn("prior_correspondence", preflight(env))
        del env["CODEX_THREAD_ID"]
        self.assertNotIn("prior_correspondence", preflight(env, "--as-client", "codex", "--as-session", session))
