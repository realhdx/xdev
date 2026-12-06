"""Antigravity introspection stays advisory, bounded and local to one authorized sidecar."""
from concurrent.futures import Future, ThreadPoolExecutor
import hashlib
from pathlib import Path
import queue
import tempfile
import threading
import unittest
from unittest.mock import patch

from src.adapters import antigravity as ag
from src.adapters import inprocess_cli


FIRST = "74b4d787-61a7-42c8-90a2-856b0e28ed0a"
OTHER = "aac42680-6fd9-48c2-a7c6-0bc16a2390af"


def metadata(chat, project="p"):
    return {"response": {"conversationMetadata": {"metadata": {
        "rootConversationId": chat, "parentConversationId": "", "nestingDepth": 0, "projectId": project}}}}


class AntigravityReadinessCacheTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.exe = self.root / "language_server.exe"
        self.cache = ag._ReadinessCache()

    def inspect(self, chat=FIRST, *, fixed=(), projects=("p",), refresh=False):
        request = {"op": "inspect", "session": chat, "readiness": True, "refresh": refresh}
        return ag._handle(self.root, self.exe, fixed, request, projects=projects, readiness_cache=self.cache)

    def test_ttl_chat_scope_and_process_boundaries(self):
        def native(exe, op, chat, *, timeout):
            self.assertEqual((op, timeout), ("get-conversation-metadata", 1.5))
            return metadata(chat)
        with patch.object(ag, "_native", side_effect=native) as host, patch.object(ag.time, "monotonic") as now:
            now.return_value = 100.0
            self.assertTrue(self.inspect()["original_chat_verified"])
            self.assertEqual(self.inspect()["observation_source"], "recent_exact_inspection")
            self.assertEqual(host.call_count, 1)
            self.assertTrue(self.inspect(OTHER)["original_chat_verified"])
            self.assertEqual(self.inspect(projects=("other",))["status"], "out_of_scope")
            self.assertEqual(host.call_count, 3)
            now.return_value += ag._ReadinessCache.TTL
            self.assertNotIn("observation_source", self.inspect())
            self.cache = ag._ReadinessCache()  # a replaced sidecar starts empty
            self.assertNotIn("observation_source", self.inspect())
            self.assertEqual(host.call_count, 5)
            with self.assertRaises(ValueError):
                self.inspect(projects=())
            self.assertEqual(host.call_count, 5)

    def test_refresh_expires_prior_evidence_and_never_caches_negative_or_unverified(self):
        with patch.object(ag, "_native", side_effect=[
                metadata(FIRST), metadata(FIRST, "denied"), {"response": {}}, metadata(FIRST)]) as host:
            self.assertTrue(self.inspect()["ok"])
            self.assertEqual(self.inspect(refresh=True)["status"], "out_of_scope")
            self.assertEqual(self.inspect()["status"], "out_of_scope")
            self.assertTrue(self.inspect()["ok"])
            self.assertEqual(host.call_count, 4)
        with patch.object(ag, "_native", return_value=metadata(OTHER)) as wrong:
            for _ in range(2):
                result = self.inspect(fixed=(FIRST,), projects=())
                self.assertFalse(result["original_chat_verified"])
            self.assertEqual(wrong.call_count, 2)

    def test_submit_checks_current_project_even_after_positive_introspection(self):
        notice_id = "wake-xdev-" + hashlib.sha256((FIRST + "\nletter").encode()).hexdigest()[:24]
        notification = {"op": "notify", "session": FIRST, "message_id": "letter", "notice_id": notice_id, "notice": notice_id}
        with patch.object(ag, "_native", side_effect=[metadata(FIRST), metadata(FIRST, "different")]) as host:
            self.assertTrue(self.inspect()["ok"])
            result = ag._handle(self.root, self.exe, (), notification, projects=("p",), readiness_cache=self.cache)
        self.assertFalse(result["native_write_attempted"])
        self.assertEqual(result["error_code"], "ANTIGRAVITY_PROJECT_OR_CHAT_UNVERIFIED")
        self.assertEqual([c.args[1] for c in host.call_args_list], ["get-conversation-metadata"] * 2)

    def test_concurrent_callers_share_an_attempt_and_can_retry_after_failed_cohort(self):
        for failed in (True, False):
            with self.subTest(failed=failed):
                self.cache = ag._ReadinessCache()
                started, release, waiting = threading.Event(), threading.Event(), queue.Queue()
                class CountedFuture(Future):
                    def result(self, timeout=None):
                        waiting.put(True)
                        return super().result(timeout)
                def native(*args, **kwargs):
                    started.set()
                    if not release.wait(3):
                        raise AssertionError("test did not release host")
                    if failed:
                        raise TimeoutError("synthetic timeout")
                    return metadata(FIRST)
                with patch.object(ag, "Future", CountedFuture), patch.object(ag, "_native", side_effect=native) as host, \
                        ThreadPoolExecutor(max_workers=5) as pool:
                    calls = [pool.submit(self.inspect) for _ in range(5)]
                    try:
                        self.assertTrue(started.wait(1))
                        for _ in range(4):
                            self.assertTrue(waiting.get(timeout=1))
                    finally:
                        release.set()
                    for call in calls:
                        if failed:
                            with self.assertRaises(TimeoutError):
                                call.result(2)
                        else:
                            self.assertTrue(call.result(2)["original_chat_verified"])
                    self.assertEqual(host.call_count, 1)
                if failed:
                    with patch.object(ag, "_native", return_value=metadata(FIRST)) as retry:
                        self.assertTrue(self.inspect()["ok"])
                        retry.assert_called_once()

    def test_many_distinct_cold_chats_bound_native_work_without_changing_existing_grants(self):
        started, release = queue.Queue(), threading.Event()
        def slow(exe, op, chat, *, timeout):
            started.put(chat)
            if not release.wait(3):
                raise AssertionError("test did not release host")
            return metadata(chat)
        with patch.object(ag, "_native", side_effect=slow) as host, ThreadPoolExecutor(max_workers=5) as pool:
            chats = [FIRST[:-1] + str(i) for i in range(self.cache.MAX_INFLIGHT)]
            futures = [pool.submit(self.inspect, chat) for chat in chats]
            try:
                self.assertEqual({started.get(timeout=1) for _ in chats}, set(chats))
                with self.assertRaises(TimeoutError):
                    self.inspect(OTHER)
                self.assertEqual(host.call_count, len(chats))
            finally:
                release.set()
            self.assertTrue(all(f.result(2)["original_chat_verified"] for f in futures))
            self.assertTrue(self.inspect(OTHER)["original_chat_verified"])
            self.assertEqual(host.call_count, len(chats) + 1)

    def test_loopback_never_follows_redirect_and_closes_on_response_error(self):
        binding = {"port": 10401, "token": "test-token"}
        request = {"op": "inspect", "session": FIRST}
        with patch.object(ag, "HTTPConnection") as factory:
            conn = factory.return_value
            response = conn.getresponse.return_value
            response.status = 302
            with self.assertRaises(OSError):
                ag._request(binding, request, timeout=1.8)
            factory.assert_called_once_with("127.0.0.1", 10401, timeout=1.8)
            self.assertEqual(conn.request.call_args.args[:2], ("POST", "/rpc"))
            conn.close.assert_called_once()
            response.read.assert_not_called()
            response.status = 200
            response.read.return_value = b"x" * (ag.MAX_BYTES + 1)
            with self.assertRaisesRegex(ValueError, "too large"):
                ag._request(binding, request)
            response.read.assert_called_once_with(ag.MAX_BYTES + 1)
            self.assertEqual(conn.close.call_count, 2)

    def test_explicit_cli_check_requests_fresh_authorized_observation(self):
        seen = []
        def bridge(binding, req, *, timeout):
            self.assertEqual(timeout, 1.8)
            seen.append(req)
            return ag._handle(self.root, self.exe, (FIRST,), req, readiness_cache=self.cache)
        with patch.object(ag, "_binding", return_value={"test": True}) as grants, \
                patch.object(ag, "_request", side_effect=bridge), patch.object(ag, "_native", return_value=metadata(FIRST)) as host:
            self.assertEqual(ag.readiness(self.root, FIRST), {"state": "ready"})
            self.assertEqual(ag.readiness(self.root, FIRST)["resolution"], "recent_exact_inspection")
            (self.root / "config.json").write_text('{"device":"sample-node","peers":{}}', encoding="utf8")
            result = inprocess_cli.invoke(["ai", "--check", "--client", "antigravity", "--session", FIRST], root=self.root)
            self.assertEqual(result.get("status"), "ready_to_attempt", result)
            self.assertTrue(seen[-1]["refresh"])
            self.assertEqual(grants.call_count, 3)
            self.assertEqual(host.call_count, 2)


if __name__ == "__main__":
    unittest.main()
