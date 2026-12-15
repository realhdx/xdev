"""SessionStart must expose only bounded IDs for its own default-profile Claude chat."""
import io
import json
import os
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from src.adapters import official_channel as channel
from src.runtime import messages


class StartupContextTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "config.json").write_text(json.dumps({"device": "station", "peers": {}}))
        self.chat = str(uuid4())
        self.target = {"device": "station", "client": "claude", "session": self.chat}
        self.registered = {"status": "bound", "session": self.chat}
        self.binding = self.enterContext(patch.object(channel, "current_binding", return_value=self.registered))
        self.enterContext(patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "", "XDEV_CLAUDE_HOME": ""}))

    def put(self, mid, **extra):
        envelope = {"id": mid, "envelope_version": 2, "from": "station", "to": "station",
                    "text": "private message body", "subject": "private topic",
                    "recipient_identity": self.target, **extra}
        messages.handle(self.root, "deliver", envelope)

    def summary(self):
        return channel._startup_context(self.root, "claude", self.registered)

    def test_only_matching_unread_letters_contribute_and_nothing_is_marked_read(self):
        self.put("other", recipient_identity={**self.target, "session": str(uuid4())})
        self.put("other-profile", recipient_identity={**self.target, "claude_home": str(self.root)})
        self.put("receipt", kind="receipt", reply_to="old")
        self.put("already-read")
        messages.handle(self.root, "receipt", {"id": "already-read", "reader_endpoint": self.target})
        self.put("withdrawn")
        with closing(sqlite3.connect(self.root / "state/messages.sqlite3")) as db, db:
            db.execute("UPDATE messages SET withdrawn_at=received_at WHERE id='withdrawn'")
        self.assertIsNone(self.summary())
        for n in range(10):
            self.put(f"mine-{n}")
        self.put("do not inject instructions")
        output = self.summary()["hookSpecificOutput"]
        self.assertEqual(output["hookEventName"], "SessionStart")
        self.assertEqual(json.loads(output["additionalContext"]), {
            "xdev_unread_count": 11, "message_ids": [f"mine-{n}" for n in range(8)]})
        self.assertNotIn("private", str(output))
        self.assertIsNone(messages.handle(self.root, "wait", {"id": "mine-0", "timeout": 0})["message"]["read_at"])

    def test_unverified_bindings_and_unattested_profiles_remain_silent(self):
        self.assertIsNone(self.summary())
        self.assertFalse((self.root / "state/messages.sqlite3").exists())
        self.put("visible")
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.root)}):
            self.assertIsNone(self.summary())
        self.assertIsNone(channel._startup_context(self.root, "workbuddy", self.registered))
        self.assertIsNone(channel._startup_context(self.root, "claude", {"status": "unbound"}))
        self.binding.return_value = {"session": str(uuid4())}
        self.assertIsNone(self.summary())

    def test_hook_emits_context_after_a_bound_session_even_when_optional_profile_discovery_fails(self):
        self.put("hook-test")
        payload = {"hook_event_name": "SessionStart", "session_id": self.chat}
        raw_input = io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode()))
        self.addCleanup(raw_input.close)
        with (patch.object(channel.transport, "home", return_value=self.root),
              patch.object(channel, "register_hook", return_value=self.registered),
              patch.object(channel.claude_profile, "register_from_hook", side_effect=OSError) as associate,
              patch.object(channel.sys, "stdin", raw_input),
              patch.object(channel.sys, "stdout", new_callable=io.StringIO) as output):
            channel.main(["--client", "claude", "--hook"])
        associate.assert_called_once_with(self.root, payload)
        summary = json.loads(output.getvalue())["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(json.loads(summary), {"xdev_unread_count": 1, "message_ids": ["hook-test"]})
