import asyncio
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.adapters import caller_context, claude, delivery_contract, inprocess_cli, official_channel, recipe_guidance, recipes, sessions
from src.runtime import messages, session_relay, wake_recovery


CHAT = "539a1be2-7850-4991-a5ba-dc3d8e97a532"


class ClaudeRecipeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "config.json").write_text(json.dumps({"device": "station", "peers": {"other": {"ssh": "test"}}}))
        self.host = {"engine_pid": 101, "engine_start": 12345678}
        self.enterContext(patch.dict("os.environ", {key: "" for key in claude.ROOT_VARIABLES}))
        self.enterContext(patch.object(official_channel, "_own_host", return_value=self.host))
        self.enterContext(patch("src.adapters.codex_receiver._private"))
        hook = {"hook_event_name": "SessionStart", "session_id": CHAT}
        self.assertEqual(official_channel.register_hook(self.root, "claude", hook)["status"], "bound")
        self.channel = official_channel.Channel(self.root, "claude")
        self.enterContext(patch.object(official_channel, "_process", side_effect=lambda pid: {
            "same_user": True, "start": self.host["engine_start"] if pid == 101 else 7654321}))
        self.channel.publish_receiver(self.channel.binding())
        self.native_legacy = claude._submit_legacy
        self.legacy = self.enterContext(patch.object(claude, "_submit_legacy", return_value={
            "ok": False, "status": "requires_activation", "diagnostic_code": "live_registration_unverified_version"}))
        submit = official_channel._submit_locked
        self.enterContext(patch.object(official_channel, "_submit_locked",
            side_effect=lambda *args, **kw: submit(*args, **kw, timeout=0)))

    def deliver(self, letter, *, queue=True, profile=None):
        endpoint = {"device": "station", "client": "claude", "session": CHAT}
        if queue:
            endpoint["delivery"] = "queue"
        if profile:
            endpoint["claude_home"] = profile
        messages.handle(self.root, "deliver", {"id": letter, "from": "other", "to": "station",
            "envelope_version": 2, "recipient_endpoint": endpoint, "text": "Which revision?",
            "sender_endpoint": {"device": "other", "client": "codex", "session": CHAT}})
        return {"id": letter, "client": "claude", "session": CHAT, **({"claude_home": profile} if profile else {})}

    def decision(self):
        return recipes.decide(self.root, "claude", CHAT, scope=claude.RECIPE_SCOPE,
                             observed=claude.CHANNEL_RECIPE, baseline=claude.BASELINE_RECIPE)

    def retire_legacy(self):
        recipes.record(self.root, "claude", CHAT, scope=claude.RECIPE_SCOPE, baseline=claude.BASELINE_RECIPE,
                       observed=claude.CHANNEL_RECIPE, message_id="bound-original-proof", accepted=True,
                       policy="permanent")
        self.assertEqual(recipes.manage(self.root, "claude", scope=claude.RECIPE_SCOPE,
                         action="retire", label=claude.BASELINE_RECIPE)["status"], "retired")

    def test_late_official_channel_receipt_trains_only_the_original_family(self):
        from src.adapters import claude_profile
        first, second = "profile-" + "a" * 24, "profile-" + "b" * 24
        item = self.deliver("family-proof")
        with patch.object(claude_profile, "lookup", return_value={**self.host, "scope": first}) as profile:
            posted = sessions.notify(self.root, item)
            receipt = official_channel._receipt(self.root, "claude", CHAT, item["id"])
            path = self.channel.directory / "requests" / (receipt["notice_id"] + ".json")
            self.assertEqual(json.loads(path.read_bytes())["recipe_scope"], first, posted)
            self.legacy.assert_not_called()
            profile.return_value = {**self.host, "scope": second}
            self.assertEqual(claude.original_recipe_scope(self.root, CHAT, item["id"]), first)
            official_channel._atomic(self.channel.directory / "responses" / path.name,
                                     {**receipt, "state": "transport_written"})
            asyncio.run(self.channel.tool("xdev_channel_receipt", {"message_id": item["id"]}))
            scopes = recipes.list_scopes(self.root, client="claude")["scopes"]
            self.assertEqual([entry["scope"] for entry in scopes], [first])
            self.assertEqual(claude.recipe_route_states(self.root, CHAT)["scope"], second)

    def test_new_process_same_chat_can_read_without_claiming_old_channel_admission(self):
        from src.adapters import claude_profile
        family_a, family_b = "profile-" + "a" * 24, "profile-" + "b" * 24
        with patch.object(claude_profile, "lookup", return_value={**self.host, "scope": family_a}) as profile:
            cases = []
            for tool, legacy in (("xdev_channel_receipt",False), ("xdev_channel_msg",False),
                                 ("xdev_channel_read",False), ("xdev_channel_read",True)):
                identifier = "same-chat-" + tool + ("-old" if legacy else "")
                item = self.deliver(identifier)
                sessions.notify(self.root, item)
                receipt = official_channel._receipt(self.root, "claude", CHAT, identifier)
                request = self.channel.directory / "requests" / (receipt["notice_id"] + ".json")
                stored = official_channel._read(request)
                self.assertEqual(stored["recipe_scope"], family_a)
                if legacy:
                    # Earlier direct Channels requests stored only the MCP server PID and birth.
                    for key in ("host_instance", "recipe_instance", "recipe_policy", "recipe_scope"):
                        stored.pop(key, None)
                    official_channel._atomic(request, stored)
                response = self.channel.directory / "responses" / request.name
                official_channel._atomic(response, {**receipt, "state":"transport_written"})
                cases.append((tool, identifier, response))
            # All three notices were written by A. B later resumes the same UUID.
            host_b = {"engine_pid":202, "engine_start":7654321}
            profile.return_value = {**host_b, "scope":family_b}
            with patch.object(official_channel, "_own_host", return_value=host_b):
                bound = official_channel.register_hook(self.root, "claude", {"hook_event_name":"SessionStart","session_id":CHAT})
                self.assertEqual(bound["status"], "bound")
            for tool, identifier, response in cases:
                with (self.subTest(tool=tool), patch.object(official_channel, "_own_host", return_value=host_b),
                      patch.object(os, "getpid", return_value=42424242)):
                    channel_b = official_channel.Channel(self.root, "claude")
                    if tool != "xdev_channel_read":
                        channel_b.publish_receiver(channel_b.binding())
                    else:
                        self.assertIsNone(channel_b.published)
                    args = {"action":"read","arguments":[identifier]} if tool == "xdev_channel_msg" else {"message_id":identifier}
                    result = asyncio.run(channel_b.tool(tool, args))
                    if tool != "xdev_channel_receipt":
                        self.assertEqual(result["status"], "read", result)
                        row = messages.handle(self.root, "wait", {"id":identifier,"timeout":0})["message"]
                        self.assertEqual(row["read_by_endpoint"]["session"], CHAT)
                    if tool == "xdev_channel_receipt" and result.get("ok"):
                        self.assertEqual(result.get("channel_admission"), "unverified", result)
                    self.assertEqual(official_channel._read(response)["state"], "transport_written")
                    scopes = recipes.list_scopes(self.root, client="claude")["scopes"]
                    self.assertFalse(any(s["scope"] in {family_a, family_b} for s in scopes))

    def test_retired_legacy_explains_queue_host_and_registration_separately(self):
        self.retire_legacy()
        cases = (
            ("no_live_registration", 0, "requires_receiver_binding", "no_live_registration", "receiver_not_registered"),
            ("session_offline", 0, "requires_activation", "session_offline", "receiver_not_registered"),
            ("no_live_registration", 1, "requires_receiver_binding", "live_registration_unverified_version", "host_contract_changed"),
            ("ambiguous_live_registration", 1, "requires_receiver_binding", "ambiguous_live_registration", "profile_unverified"),
            ("discovery_incomplete", 0, "requires_receiver_binding", "discovery_incomplete", "profile_unverified"),
        )
        with patch.object(claude, "registered_channel", return_value=False), patch.object(official_channel, "_submit_locked") as post:
            for i, (seen, count, status, reason, feedback) in enumerate(cases):
                # An unverified registration count carries no exact host version.
                # Ignore arbitrary version text or private fields on diagnostics.
                found = {"registration": None, "reason": seen, "unverified_live": count, "version": "2.1.331",
                         "home": str(self.root / "private-receiver")}
                with self.subTest(seen=seen, count=count), patch.object(claude, "effective_root", return_value=found):
                    notice = self.deliver(f"retired-queue-{i}")
                    reply = sessions.notify(self.root, notice)
                    self.assertEqual((reply["status"], reply["diagnostic_code"]), (status, reason))
                    self.assertEqual(reply["channel_registration"], "missing")
                    self.assertTrue(reply["queue_eligible_for_letter"])
                    self.assertEqual(reply["host_check"]["reason"], reason)
                    self.assertEqual(reply["recipe_feedback"]["reason"], feedback)
                    self.assertNotIn("2.1.331", str(reply))
                    self.assertNotIn("private-receiver", str(reply))
                    self.assertEqual(recipe_guidance.signal(reply["recipe_feedback"])["reason"], feedback)
                    if reply["recipe_feedback"]["can_retry_after_check"]:
                        public = recipe_guidance.sender_feedback(reply["recipe_feedback"], "claude", CHAT, notice["id"])
                        for detail in (reply["recipe_feedback"], public):
                            self.assertIn("--queue", detail["receiver_check"]["check_args"])
                            self.assertEqual(detail["receiver_cli_args"][-1], notice["id"])
            self.legacy.assert_not_called()
            post.assert_not_called()

    def test_live_pinned_version_and_unknown_channel_are_distinct_from_missing(self):
        self.retire_legacy()
        found = {"registration": {"version": claude.VERSION, "metadata": "local-only-metadata"},
                 "unverified_live": 0, "reason": None}
        with patch.object(claude, "effective_root", return_value=found), patch.object(official_channel, "_submit_locked") as post:
            with patch.object(claude, "registered_channel", return_value=False):
                missing = sessions.notify(self.root, self.deliver("known-live-no-queue"))
            self.assertEqual(missing["diagnostic_code"], "no_host_receiver")
            self.assertEqual(missing["host_check"], {"state": "ready", "host_version": claude.VERSION})
            with patch.object(claude, "registered_channel", side_effect=PermissionError("local-only-reason")):
                unknown = sessions.notify(self.root, self.deliver("uncertain-channel"))
            # Two actual fixture registrations for one chat are also indeterminate.
            records = self.channel.directory / "receivers"
            (records / "duplicate.json").write_bytes(next(records.iterdir()).read_bytes())
            ambiguous = sessions.notify(self.root, self.deliver("two-channel-receivers"))
            for reply in (unknown, ambiguous):
                self.assertEqual(reply["channel_registration"], "unverified")
                self.assertEqual(reply["diagnostic_code"], "channel_binding_unverified")
                self.assertFalse(reply["recipe_feedback"]["can_retry_after_check"])
                self.assertNotIn("local-only", str(reply))
            self.legacy.assert_not_called()
            post.assert_not_called()

    def test_retired_send_now_explains_local_policy_without_probing_or_queueing(self):
        self.retire_legacy()
        with patch.object(claude, "effective_root") as host, patch.object(claude, "registered_channel") as registration:
            with patch.object(official_channel, "_submit_locked") as post:
                reply = sessions.notify(self.root, self.deliver("immediate-only", queue=False))
            self.assertEqual(reply["error_code"], "CLAUDE_RECIPE_RETIRED")
            self.assertEqual(reply["diagnostic_code"], "legacy_recipe_retired")
            self.assertEqual(reply["channel_registration"], "not_checked")
            self.assertFalse(reply["queue_eligible_for_letter"])
            self.assertFalse(reply["recipe_feedback"]["can_retry_after_check"])
            self.assertNotIn("host_check", reply)
            self.legacy.assert_not_called()
            post.assert_not_called()
            host.assert_not_called()
            registration.assert_not_called()

    def test_retirement_keeps_original_admission_and_explicit_profile(self):
        self.retire_legacy()
        notice = self.deliver("already-confirmed", queue=False)
        notice_id = "wake-xdev-" + hashlib.sha256(f"claude\n{CHAT}\n{notice['id']}".encode()).hexdigest()[:24]
        directory = self.root / "projects" / "session"
        directory.mkdir(parents=True)
        marker = f"[xdev external AI notice {notice_id}] exact original notice"
        (directory / (CHAT + ".jsonl")).write_text(json.dumps({
            "type": "user", "sessionId": CHAT, "message": {"content": marker}}) + "\n")
        with closing(claude._admissions(self.root)) as db, db:
            db.execute("INSERT INTO admissions VALUES (?,?,?,?,1)", (CHAT, notice["id"], str(self.root), notice_id))
        self.legacy.side_effect = self.native_legacy
        with patch.object(claude, "_write_bounded") as write, patch.object(official_channel, "_submit_locked") as post:
            reply = sessions.notify(self.root, notice)
            self.assertEqual(reply["status"], "already_admitted")
            self.assertEqual(reply["evidence"], "original_trace_user_marker")
            self.legacy.side_effect = None
            self.legacy.return_value = {"ok": False, "status": "requires_activation", "diagnostic_code": "session_offline"}
            explicit = self.deliver("fixed-profile", profile=str(self.root / "other-profile"))
            with patch.object(claude, "recipe_route_states", side_effect=AssertionError("default recipe in pinned profile")):
                self.assertEqual(sessions.notify(self.root, explicit)["diagnostic_code"], "session_offline")
            write.assert_not_called()
            post.assert_not_called()

    def test_exact_bound_receipt_learns_permanent_and_same_id_is_not_written_again(self):
        notice = self.deliver("m-1")
        with recipe_guidance.local_choice("claude", CHAT, "m-1", "permanent"):
            first = sessions.notify(self.root, notice)
        self.assertEqual(first["status"], "unknown")
        self.assertEqual(self.decision()["state"], "unmatched")
        receipt = official_channel._receipt(self.root, "claude", CHAT, "m-1")
        request = self.channel.directory / "requests" / (receipt["notice_id"] + ".json")
        before = request.read_bytes()
        self.assertEqual(sessions.notify(self.root, notice)["status"], "unknown")
        self.assertEqual(request.read_bytes(), before)
        self.legacy.assert_called_once()
        # Simulate completion of the host transport separately from the actual
        # bound-channel tool call. A transport write is never used to learn.
        response = self.channel.directory / "responses" / request.name
        official_channel._atomic(response, {**receipt, "state": "transport_written"})
        self.assertEqual(sessions.notify(self.root, notice)["status"], "unknown")
        self.assertEqual(self.decision()["state"], "unmatched")
        read = asyncio.run(self.channel.tool("xdev_channel_receipt", {"message_id": "m-1"}))
        self.assertEqual(read["read_scope"], "session")
        self.assertEqual(self.decision()["state"], "canonical")
        accepted = sessions.notify(self.root, notice)
        self.assertEqual(accepted["status"], "already_admitted")
        # A message-only read can train the recipe but cannot prove notification placement.
        self.assertEqual(accepted["read_status"], "unverified")
        self.assertEqual(delivery_contract.acceptance(accepted, "queue", sessions.descriptor("claude"))["scope"],
                         "unknown")
        self.assertEqual(request.read_bytes(), before)
        sessions.notify(self.root, self.deliver("m-2"))
        self.legacy.assert_called_once()

    def test_completed_prior_and_repeated_bound_reads_cannot_initialize_learning(self):
        notice = self.deliver("old-read")
        with recipe_guidance.local_choice("claude", CHAT, notice["id"], "permanent"):
            self.assertEqual(sessions.notify(self.root, notice)["status"], "unknown")
        receipt = official_channel._receipt(self.root, "claude", CHAT, notice["id"])
        response = self.channel.directory / "responses" / (receipt["notice_id"] + ".json")
        official_channel._atomic(response, {**receipt, "state": "read"})
        self.assertEqual(sessions.notify(self.root, notice)["status"], "already_admitted")
        for tool, args in (("xdev_channel_receipt", {"message_id": notice["id"]}),
                           ("xdev_channel_msg", {"action": "read", "arguments": [notice["id"]]})):
            self.assertEqual(asyncio.run(self.channel.tool(tool, args))["status"], "read")
        self.assertEqual(self.decision()["state"], "unmatched")
        self.assertFalse((self.root / "state" / "adapter-recipes.sqlite3").exists())

    def test_retirement_applies_to_new_default_trials_and_preserves_pinned_profiles(self):
        def decision(root, client, session, *, scope, baseline, observed):
            return {"state": "retired" if observed == self.retired_label else "canonical"}

        with patch.object(recipes, "decide", side_effect=decision):
            self.retired_label = claude.CHANNEL_RECIPE
            with patch.object(official_channel, "_submit_locked", side_effect=AssertionError("retired fallback")):
                result = sessions.notify(self.root, self.deliver("retired-channel"))
                self.assertEqual(result["status"], "requires_activation")
                self.assertFalse(result["recipe_feedback"]["can_retry_after_check"])
            self.retired_label = claude.BASELINE_RECIPE
            self.legacy.reset_mock()
            result = sessions.notify(self.root, self.deliver("retired-baseline", queue=False))
            self.assertEqual(result["error_code"], "CLAUDE_RECIPE_RETIRED")
            self.legacy.assert_not_called()
            sessions.notify(self.root, self.deliver("private-profile", profile=str(self.root / "private")))
            self.legacy.assert_called_once()

    def test_prior_legacy_receipt_stays_a_replay_after_learning_history_expires(self):
        self.legacy.return_value = {"ok": True, "status": "already_admitted",
                                    "evidence": "original_trace_user_marker"}
        with patch.object(recipes, "record", wraps=recipes.record) as learn:
            result = sessions.notify(self.root, self.deliver("old-baseline", queue=False))
        self.assertEqual(result["status"], "already_admitted")
        self.assertTrue(learn.call_args.kwargs["replayed"])
        self.assertFalse((self.root / "state" / "adapter-recipes.sqlite3").exists())

    def test_send_now_and_explicit_profile_never_downgrade_to_the_channel(self):
        for notice in (self.deliver("instant", queue=False), self.deliver("profile", profile=str(self.root / "chosen"))):
            result = sessions.notify(self.root, notice)
            self.assertEqual(result["status"], "requires_activation")
            self.assertIn("inspection_checklist", result["recipe_feedback"])
        # A local operator may choose stricter placement on a queued letter.
        notice = self.deliver("operator-immediate")
        result = session_relay.notify_local(self.root, notice, selected_mode="send_now")
        self.assertEqual(result["status"], "requires_activation")
        self.assertEqual(list((self.channel.directory / "requests").iterdir()), [])

    def test_previous_legacy_write_and_unverified_legacy_outcome_block_switch(self):
        notice = self.deliver("legacy-attempt")
        with closing(claude._admissions(self.root)) as db, db:
            db.execute("INSERT INTO admissions VALUES (?,?,?,?,0)", (CHAT, notice["id"], str(self.root), "legacy-marker"))
        self.legacy.return_value = {"ok": False, "status": "unknown", "outcome": "unknown"}
        self.assertEqual(sessions.notify(self.root, notice)["status"], "unknown")
        self.assertEqual(sessions.notify(self.root, self.deliver("unknown"))["status"], "unknown")
        self.assertEqual(list((self.channel.directory / "requests").iterdir()), [])

    def test_no_registration_or_offline_is_reachability_without_drift(self):
        for code in ("session_offline", "no_live_registration", "discovery_incomplete", "ambiguous_original_trace"):
            with self.subTest(code=code), patch.object(claude, "registered_channel", return_value=None):
                self.legacy.return_value = {"ok": False, "status": "requires_activation", "diagnostic_code": code}
                result = sessions.notify(self.root, self.deliver(code))
                self.assertEqual(result["diagnostic_code"], code)
                self.assertNotIn("recipe_feedback", result)
        self.assertEqual(list((self.channel.directory / "requests").iterdir()), [])

    def test_retry_guidance_only_offered_for_an_eligible_alternate_receiver(self):
        from src.adapters import recipe_guidance
        self.legacy.return_value = {"ok": False, "status": "requires_activation",
                                    "diagnostic_code": "live_registration_unverified_version"}
        with patch.object(claude, "registered_channel", return_value=False):
            for ident, queue, profile, eligible in (("now", False, None, False),
                    ("pinned", True, str(self.root / "profile"), False), ("queued", True, None, True)):
                with self.subTest(ident=ident):
                    notice = self.deliver(ident, queue=queue, profile=profile)
                    reply = sessions.notify(self.root, notice)
                    local = reply["recipe_feedback"]
                    remote = recipe_guidance.sender_feedback(local, "claude", CHAT, ident)
                    for detail in (local, remote):
                        self.assertEqual(detail["can_retry_after_check"], eligible)
                        self.assertEqual("receiver_cli_args" in detail, eligible)
                        self.assertEqual("--queue" in detail["receiver_check"]["check_args"], eligible)

    def test_version_feedback_requires_a_positive_live_observation(self):
        self.legacy.side_effect = self.native_legacy
        with patch.object(claude, "registered_channel", return_value=None), patch.object(claude, "_write_bounded") as write:
            for count in (0, 1):
                with patch.object(claude, "_select_home", return_value=(None, None, "no_live_registration", count)):
                    result = sessions.notify(self.root, self.deliver("possible-version-" + str(count)))
                if count:
                    self.assertEqual(result["recipe_feedback"]["reason"], "host_contract_changed")
                else:
                    self.assertNotIn("recipe_feedback", result)
            write.assert_not_called()
        self.assertEqual(self.decision()["state"], "unmatched")

    def test_channel_inspection_is_read_only_and_keeps_unknown_distinct_from_missing(self):
        missing = self.root / "unused"
        with patch.object(official_channel, "_base", side_effect=AssertionError("created state or changed ACLs")):
            self.assertFalse(official_channel.inspect_registered(missing, "claude", CHAT))
            self.assertFalse(missing.exists())
            self.assertTrue(official_channel.inspect_registered(self.root, "claude", CHAT))
            with patch.object(official_channel, "_read", side_effect=PermissionError):
                with self.assertRaises(PermissionError):
                    official_channel.inspect_registered(self.root, "claude", CHAT)
            records = self.channel.directory / "receivers"
            (records / "duplicate.json").write_bytes(next(records.iterdir()).read_bytes())
            with self.assertRaisesRegex(ValueError, "Multiple"):
                official_channel.inspect_registered(self.root, "claude", CHAT)

    def test_unknown_sender_or_profile_choice_never_creates_a_receiver_request(self):
        notice = self.deliver("override")
        with patch.dict("os.environ", {"CLAUDE_CONFIG_DIR": str(self.root / "chosen")}):
            self.assertEqual(sessions.notify(self.root, notice)["status"], "requires_activation")
        self.legacy.return_value = {"ok": False, "status": "requires_activation",
                                    "diagnostic_code": "ambiguous_live_registration"}
        self.assertEqual(sessions.notify(self.root, self.deliver("ambiguous"))["status"], "requires_activation")
        self.assertEqual(list((self.channel.directory / "requests").iterdir()), [])

    def test_readiness_recovers_the_original_queue_when_its_exact_channel_loads(self):
        notice = self.deliver("wake-later")
        offline = {"registration": None, "reason": "no_live_registration"}
        self.legacy.return_value = {"ok": False, "status": "requires_activation", "diagnostic_code": "no_live_registration"}
        with patch.object(claude, "effective_root", return_value=offline):
            with patch.object(claude, "registered_channel", return_value=None):
                refused = sessions.notify(self.root, notice)
                self.assertFalse(wake_recovery._ready(self.root, notice))
                self.assertTrue(wake_recovery.remember(self.root, notice, refused, route="local")["scheduled"])
            self.assertTrue(wake_recovery._ready(self.root, notice))
            self.assertFalse(wake_recovery._ready(self.root, self.deliver("no-queue", queue=False)))
            self.assertFalse(wake_recovery._ready(self.root, self.deliver("other-profile", profile=str(self.root / "chosen"))))
            self.assertEqual(wake_recovery.recover(self.root, notice["id"], route="local")["status"], "wake_unconfirmed")
            self.assertEqual(wake_recovery.recover(self.root, notice["id"], route="local")["status"], "wake_unconfirmed")
        requests = list((self.channel.directory / "requests").iterdir())
        self.assertEqual([json.loads(path.read_text())["message_id"] for path in requests], ["wake-later"])

    def test_unselected_alias_receipts_do_not_teach_the_physical_address(self):
        notice = self.deliver("separate-route")
        receipt = official_channel._receipt(self.root, "claude", CHAT, notice["id"])
        response = self.channel.directory / "responses" / (receipt["notice_id"] + ".json")
        official_channel._atomic(response, {**receipt, "state": "transport_written"})
        self.assertEqual(asyncio.run(self.channel.tool("xdev_channel_receipt", {"message_id": notice["id"]}))["status"], "read")
        self.assertEqual(self.decision()["state"], "unmatched")

    def test_sender_status_observes_a_late_official_receipt_without_redispatch(self):
        ident = "delayed-official-read"
        args = ["msg", "send", "--to", "station", "--client", "claude", "--session", CHAT, "--queue",
                "--id", ident, "--text", "Please review.", "--wait-reply", "0"]
        sender = "session-00000000-0000-4000-8000-000000000001"
        with patch("src.runtime.wake_worker.ensure", return_value="running"), \
                patch.object(sessions, "discover", return_value={"status": "not_available"}), caller_context.bind_dsh(sender):
            sent = inprocess_cli.invoke(args, root=self.root)
            self.assertEqual(sent["delivery"]["state"], "pending_wake", sent)
            receipt = official_channel._receipt(self.root, "claude", CHAT, ident)
            name = receipt["notice_id"] + ".json"
            request = self.channel.directory / "requests" / name
            original = request.read_bytes()
            official_channel._atomic(self.channel.directory / "responses" / name, {**receipt, "state": "transport_written"})
            with patch.object(official_channel, "_submit_locked", side_effect=AssertionError("duplicate delivery")):
                before = inprocess_cli.invoke(["msg", "status", ident], root=self.root)
                self.assertEqual(before["delivery"]["state"], "pending_wake", before)
                read = asyncio.run(self.channel.tool("xdev_channel_receipt", {"message_id": ident}))
                self.assertEqual(read["read_scope"], "session")
                after = inprocess_cli.invoke(["msg", "status", ident], root=self.root)
                self.assertEqual(after["delivery"]["state"], "read", after)
                self.assertEqual(request.read_bytes(), original)
        self.legacy.assert_called_once()

    def test_corrupt_learning_database_preserves_original_receipt_and_reports_degradation(self):
        history = self.root / "state" / "adapter-recipes.sqlite3"
        original = b"existing damaged recipe history" * 64
        notice = self.deliver("degraded")
        posted = sessions.notify(self.root, notice)
        self.assertEqual(posted["status"], "unknown")
        # The request now exists. Losing learning storage cannot erase its genuine receipt.
        history.write_bytes(original)
        receipt = official_channel._receipt(self.root, "claude", CHAT, notice["id"])
        response = self.channel.directory / "responses" / (receipt["notice_id"] + ".json")
        official_channel._atomic(response, {**receipt, "state": "transport_written"})
        read = asyncio.run(self.channel.tool("xdev_channel_receipt", {"message_id": notice["id"]}))
        self.assertEqual((read["read_scope"], read["recipe_state"]), ("session", "history_unavailable"))
        checked = sessions.notify(self.root, notice)
        self.assertEqual((checked["status"], checked["recipe_state"]), ("already_admitted", "history_unavailable"))
        self.assertEqual(history.read_bytes(), original)
        self.legacy.assert_called_once()

    def test_original_marker_requires_attributed_input_and_gets_original_session_scope(self):
        root = self.root / "projects" / "session"
        root.mkdir(parents=True)
        path = root / (CHAT + ".jsonl")
        marker = "[xdev external AI notice wake-xdev-test]"
        def save(role, body):
            path.write_text(json.dumps({"type": role, "sessionId": CHAT, "message": {"content": body}}) + "\n")
        for role, body in [("assistant", marker + " Hello"), ("user", "See previous: " + marker)]:
            save(role, body)
            self.assertIsNone(claude._trace_marker(self.root, CHAT, marker))
        save("user", marker + " Hello")
        result = {"client": "claude", "ok": True, "status": "admitted",
                  **claude._trace_marker(self.root, CHAT, marker)}
        spec = sessions.descriptor("claude")
        self.assertEqual(delivery_contract.acceptance(result, "send_now", spec)["scope"], "original_session")
        for key, value in (("evidence", None), ("ok", False), ("status", "unknown")):
            self.assertEqual(delivery_contract.acceptance({**result, key: value}, "send_now", spec)["scope"], "unknown")
