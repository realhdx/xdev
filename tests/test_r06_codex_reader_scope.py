"""A device-level read should never be used to time the addressed chat on the v1 wire."""
from unittest.mock import patch

from test_claude_p4_routes import P4Base, SENDER
from src.runtime import mail_lifecycle, wake_source


class ReceiverScope(P4Base):
    def test_only_exact_session_read_is_passed_to_the_legacy_report(self):
        self.enable()
        self.start(pid=770)
        self.send("scope-w1")
        self.assertEqual(self.file_changed()[0], 2)
        self.read("scope-w1")
        cmd = {"op": "status", "id": "scope-w1", "operation_id": wake_source.QUERY,
               "actor": {"device": "station", "client": "codex", "session": SENDER}}
        snapshot = mail_lifecycle._snapshot
        for scope in ("device", None, "session"):
            with self.subTest(scope=scope), patch.object(
                    mail_lifecycle, "_snapshot", side_effect=lambda *a: dict(snapshot(*a), read_scope=scope)
            ), patch.object(wake_source, "local_facts", return_value=None) as report:
                status = mail_lifecycle.apply(self.root, cmd)
                self.assertTrue(status["read_at"])
                self.assertEqual(report.call_args.kwargs["read_at"], status["read_at"] if scope == "session" else None)
