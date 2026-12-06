"""Exercise the real mailbox, sidecar handler, trace reader and local recipe store."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.adapters import antigravity, recipe_guidance, recipes
from src.runtime import messages


FIRST = "b70f91d1-4922-4c37-813a-100a60705026"
SECOND = "14fbdf42-9699-491c-a049-1d037698f950"


class AntigravityRecipeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.bridge = self.root / "state/antigravity-native"
        self.bridge.mkdir(parents=True)
        self.home = self.root / "home"
        self.last_notice = None
        self.flush = "late"
        self.writes = 0
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.enterContext(patch.object(antigravity, "_binding", return_value={"test": True}))
        self.enterContext(patch.object(antigravity, "_request", side_effect=self.dispatch))
        self.enterContext(patch.object(antigravity, "_native", side_effect=self.host))
        self.sleep = self.enterContext(patch.object(antigravity.time, "sleep", side_effect=self.tick))

    def dispatch(self, binding, payload):
        return antigravity._handle(self.bridge, self.bridge / "language_server.exe", [FIRST, SECOND],
                                   payload, recipe_root=self.root)

    def host(self, executable, method, *args):
        if method == "send-message":
            self.writes += 1
            _, chat, notice = args
            self.last_notice = (chat, notice)
            if self.flush == "immediate":
                self.write_trace(chat, notice)
        return {"response": {"accepted": True}}

    def tick(self, delay):
        if self.flush == "delayed":
            self.write_trace(*self.last_notice)

    def write_trace(self, chat, notice, role="SYSTEM_MESSAGE"):
        target = self.home / ".gemini/antigravity/brain" / chat / ".system_generated/logs/transcript.jsonl"
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"type": role, "content": notice, "step_index": 3}) + "\n")

    def send(self, identifier, chat=FIRST):
        participant = {"device": "receiver", "client": "antigravity", "session": chat}
        messages.handle(self.root, "deliver", {"from": "sender", "to": "receiver", "text": "test body",
                        "subject": "Review", "envelope_version": 2, "communication_intent": "request_reply",
                        "id": identifier, "recipient_identity": participant})
        return antigravity.submit(self.root, identifier, chat)

    def plan(self, session=FIRST):
        return recipes.decide(self.root, "antigravity", session, scope=antigravity.RECIPE_SCOPE,
                              baseline=antigravity.TRACE_IMMEDIATE, observed=antigravity.TRACE_DEFERRED)

    def test_usual_receipt_admits_without_delay_or_recipe_prompt(self):
        self.flush = "immediate"
        result = self.send("fast")
        self.assertEqual(result["status"], "admitted")
        self.assertNotIn("recipe_feedback", result)
        self.assertNotIn("_trace_recipe", result)
        self.assertEqual(self.writes, 1)
        self.sleep.assert_not_called()
        self.assertFalse(self.plan()["matched"])

    def test_verified_delayed_receipts_change_the_next_observation_window(self):
        self.flush = "delayed"
        self.assertEqual(self.send("slow-a")["status"], "admitted")
        self.sleep.assert_called_once_with(0.15)
        self.assertEqual(self.plan()["state"], "candidate")
        self.sleep.reset_mock()
        self.assertEqual(self.send("slow-b", SECOND)["status"], "admitted")
        self.sleep.assert_called_once_with(0.45)
        self.assertEqual(self.send("slow-a")["status"], "already_admitted")
        self.assertEqual(self.plan()["state"], "candidate")
        self.assertEqual(self.send("slow-c")["status"], "admitted")
        self.assertEqual(self.plan()["state"], "canonical")
        self.assertEqual(self.writes, 3)
        self.flush = "immediate"
        self.sleep.reset_mock()
        self.assertEqual(self.send("fast-again")["status"], "admitted")
        self.sleep.assert_not_called()

    def test_unobserved_write_remains_unknown_until_same_chat_exact_notice(self):
        result = self.send("later")
        self.assertEqual(result["status"], "unknown")
        self.assertIn("recipe_feedback", result)
        self.assertFalse(self.plan()["matched"])
        self.assertEqual(sum(c.args[0] for c in self.sleep.call_args_list), 0.8)
        _, notice = self.last_notice
        self.write_trace(SECOND, notice)
        self.write_trace(FIRST, notice, "ASSISTANT_MESSAGE")
        self.write_trace(FIRST, notice.replace("later", "other"))
        duplicate = self.send("later")
        self.assertEqual(duplicate["status"], "unknown")
        self.assertFalse(duplicate["recipe_feedback"]["can_retry_after_check"])
        self.write_trace(FIRST, notice)
        later = self.send("later")
        self.assertEqual(later["status"], "already_admitted")
        self.assertTrue(later["native_write_confirmed"])
        self.assertEqual(self.writes, 1)
        # A trace found on later manual lookup does not prove subsecond flush latency.
        self.assertFalse(self.plan()["matched"])

    def test_preexisting_host_receipt_cannot_seed_a_new_history_store(self):
        self.flush = "delayed"
        # The previous installation recorded the real host admission but had no learning journal.
        with patch.object(recipes, "record", return_value={}):
            self.assertEqual(self.send("legacy-accepted")["status"], "admitted")
        journal = self.root / "state/adapter-recipes.sqlite3"
        self.assertFalse(journal.exists())
        with recipe_guidance.local_choice("antigravity", FIRST, "legacy-accepted", "permanent"):
            self.assertEqual(self.send("legacy-accepted")["status"], "already_admitted")
        self.assertFalse(journal.exists())
        self.assertFalse(self.plan()["matched"])
        self.assertEqual(self.writes, 1)
        self.assertEqual(self.send("fresh-native")["status"], "admitted")
        self.assertEqual(self.plan()["state"], "candidate")
        self.assertEqual(self.writes, 2)

    def test_unrecorded_old_fast_admission_cannot_restore_the_superseded_baseline(self):
        self.flush = "immediate"
        with patch.object(recipes, "record", return_value={}):
            self.assertEqual(self.send("old-fast")["status"], "admitted")
        self.flush = "delayed"
        with recipe_guidance.local_choice("antigravity", FIRST, "new-live", "permanent"):
            self.assertEqual(self.send("new-live")["status"], "admitted")
        self.assertTrue(self.plan()["matched"])
        before = self.plan()["state"]
        self.assertEqual(self.send("old-fast")["status"], "already_admitted")
        self.assertEqual(self.plan()["state"], before)
        self.assertEqual(self.writes, 2)

    def test_local_policy_uses_the_original_verified_receipt(self):
        self.flush = "delayed"
        with recipe_guidance.local_choice("antigravity", FIRST, "manual", "temporary"):
            self.assertEqual(self.send("manual")["status"], "admitted")
        self.assertEqual(self.plan(FIRST)["state"], "temporary")
        self.assertEqual(self.plan(SECOND)["state"], "unmatched")
        with recipe_guidance.local_choice("antigravity", FIRST, "manual", "permanent"):
            self.assertEqual(self.send("manual")["status"], "already_admitted")
        self.assertEqual(self.plan(SECOND)["state"], "canonical")
        self.assertEqual(self.writes, 1)

    def test_incoming_payload_cannot_select_an_operator_policy(self):
        self.flush = "delayed"
        with patch.object(antigravity, "_request", side_effect=lambda b, p: self.dispatch(b, {
                **p, "recipe_policy": "permanent", "_trace_recipe": "unrecognized"})):
            self.assertEqual(self.send("remote-choice")["status"], "admitted")
        self.assertEqual(self.plan()["state"], "candidate")

    def test_only_the_sidecars_exact_native_evidence_can_train_it(self):
        self.flush = "immediate"
        with patch.object(antigravity, "_request", return_value={
                "ok": True, "status": "admitted", "client": "antigravity", "session": FIRST,
                "message_id": "another-msg", "notice_id": "wrong", "_trace_recipe": antigravity.TRACE_DEFERRED}):
            self.assertEqual(self.send("intended")["status"], "unknown")
        self.assertFalse(self.plan()["matched"])
        self.assertEqual(self.writes, 0)

    def test_huge_unterminated_jsonl_and_partial_record_recover_with_bounded_reads(self):
        notice = "wake-xdev-" + "1" * 24
        path = self.home / ".gemini/antigravity/brain" / FIRST / ".system_generated/logs/transcript.jsonl"
        path.parent.mkdir(parents=True)
        row = json.dumps({"type": "USER_INPUT", "content": notice,
                          "step_index": {"private": "example"}, "created_at": "account details"}).encode()
        with path.open("wb") as stream:
            stream.seek(70 * 1024 * 1024)
            stream.write(b"x")
        real_open = Path.open
        samples = []

        class BoundedReader:
            def __init__(self, stream):
                self.stream = stream
                self.count = 0
            def __enter__(self):
                samples.append(self)
                return self
            def __exit__(self, *args):
                self.stream.close()
            def __getattr__(self, key):
                return getattr(self.stream, key)
            def readline(self, n=-1):
                if not 0 <= n <= antigravity.TRACE_TAIL_BYTES:
                    raise AssertionError("unbounded line allocation")
                data = self.stream.readline(n)
                self.count += len(data)
                return data

        def open_path(selected, *args, **kwargs):
            stream = real_open(selected, *args, **kwargs)
            return BoundedReader(stream) if selected == path and args == ("rb",) else stream

        tick_count = 0
        def tick(_delay):
            nonlocal tick_count
            with path.open("ab") as stream:
                stream.write(b"\n" + row[:-6] if tick_count == 0 else row[-6:] + b"\n")
            tick_count += 1

        self.sleep.side_effect = tick
        with patch.object(Path, "open", new=open_path):
            observed, template = antigravity._observe_submission(self.root, FIRST, notice)
        self.assertEqual((observed["kind"], template), ("native_original_session_notice", antigravity.TRACE_DEFERRED))
        self.assertIsNone(observed["step_index"])
        self.assertIsNone(observed["created_at"])
        self.assertEqual(len(samples), 3)
        self.assertTrue(all(s.count <= antigravity.TRACE_TAIL_BYTES for s in samples))

    def test_lost_native_result_leaves_open_diagnostic_without_inviting_resend(self):
        with patch.object(antigravity, "_request", side_effect=TimeoutError("secret details")):
            answer = self.send("unknown")
        self.assertEqual(answer["status"], "unknown")
        checked = answer["recipe_feedback"]
        self.assertEqual(checked["reason"], "unclassified_receiver")
        self.assertFalse(checked["can_retry_after_check"])
        self.assertNotIn("drift_diff", checked)
        self.assertNotIn("secret details", json.dumps(answer))

    def test_local_history_error_preserves_confirmed_admission(self):
        self.flush = "delayed"
        with patch.object(recipes, "record", side_effect=OSError("simulated local history failure")):
            result = self.send("history-error")
        self.assertEqual(result["status"], "admitted")
        self.assertEqual(result["recipe_state"], "history_unavailable")
        self.assertEqual(self.send("history-error")["status"], "already_admitted")
        self.assertEqual(self.writes, 1)
