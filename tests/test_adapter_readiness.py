import hashlib
import importlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.adapters import sessions


SESSION = "00000000-0000-4000-8000-000000000001"
UNKNOWN = {"state": "unknown", "reason": "no_read_only_probe"}
# A local path inside a failure. No readiness output may repeat it or the exception message.
PRIVATE = r"C:\Users\someone\AppData\Local\Claude-private\sessions\4242.json"
ROOT_VARIABLES = ("XDEV_DSH_BRIDGE", "XDEV_CLAUDE_HOME", "CLAUDE_CONFIG_DIR", "CODEX_THREAD_ID")


def _isolate_environment(test):
    test.enterContext(patch.dict(os.environ))
    for name in ROOT_VARIABLES:
        os.environ.pop(name, None)


class SyntheticClaude:
    """One registration file under a temporary home plus the process identity it claims."""

    def __init__(self, home, *, pid=4242, version="2.1.325", image_version="2.1.325", alive=True):
        self.home, self.pid, self.alive = Path(home), pid, alive
        directory = self.home / "sessions"
        directory.mkdir(parents=True, exist_ok=True)
        pipe = "\\\\.\\pipe\\LOCAL\\cc-msg-" + "0123456789abcdef" * 2
        row = {"sessionId": SESSION, "pid": pid, "version": version, "peerProtocol": 1, "procStartFt": "1337",
               "pidDomain": "win32:test-host", "messagingSocketPath": pipe}
        (directory / f"{pid}.json").write_text(json.dumps(row), encoding="utf-8")
        # The hook checks that the key file exists; it must never read it.
        key = directory / f"{pid}.{hashlib.sha256(pipe.lower().encode()).hexdigest()}.key"
        key.write_text('{"peerToken": "never-read-by-readiness"}', encoding="utf-8")
        self.identity = {"start": "1337", "same_user": True, "pid_domain": "win32:test-host",
                         "image": f"C:/Users/x/AppData/Roaming/Claude/claude-code/{image_version}/0123456789ab/claude.exe"}

    def process(self, pid):
        return self.identity if self.alive and pid == self.pid else None


class AdapterReadinessHookTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _isolate_environment(self)

    def _tree(self):
        return sorted(str(path.relative_to(self.root)) for path in self.root.rglob("*"))

    def test_every_builtin_adapter_has_no_hook_or_gives_a_valid_answer_and_writes_nothing(self):
        samples = {"opencode": "ses_readiness", "dsh": "session-" + SESSION}
        hooks = set()
        for client, spec in sessions.ADAPTERS.items():
            with self.subTest(client):
                provider = importlib.import_module(spec["module"])
                if hasattr(provider, "readiness"):
                    hooks.add(client)
                before = self._tree()
                # A profile inside the temporary root keeps the claude scan off the real user profile.
                profile = str(self.root / "profile") if spec.get("profile_field") else None
                found = sessions.readiness(self.root, client, samples.get(client, SESSION), profile)
                if client in hooks:
                    self.assertTrue(sessions._readiness_answer(found, provider.READINESS_DETAILS))
                else:
                    self.assertEqual(found, UNKNOWN)
                self.assertEqual(self._tree(), before)
        # Coverage of this change; other providers keep address_only until they gain a read-only probe.
        self.assertEqual(hooks, {"dsh", "claude", "antigravity"})

    def test_third_party_and_hookless_clients_report_unknown(self):
        self.assertEqual(sessions.readiness(self.root, "example-app", "chat-1"), UNKNOWN)
        self.assertEqual(sessions.readiness(self.root, "codex", SESSION, str(self.root)), UNKNOWN)
        with self.assertRaises(ValueError):
            sessions.readiness(self.root, "Not A Client", SESSION)

    def test_profile_is_passed_only_to_clients_with_a_profile_field(self):
        home = str(self.root / "work" / ".claude")
        with patch("src.adapters.claude.readiness", return_value={"state": "ready"}) as claude_hook, \
                patch("src.adapters.dsh.readiness", return_value={"state": "ready"}) as dsh_hook:
            sessions.readiness(self.root, "claude", SESSION, home)
            sessions.readiness(self.root, "dsh", SESSION)
        claude_hook.assert_called_once_with(self.root, SESSION, home)
        dsh_hook.assert_called_once_with(self.root, SESSION)

    def test_answers_outside_the_defined_fields_and_codes_are_rejected(self):
        invalid = (None, {"state": "maybe"}, {"status": "ready"}, {"state": "ready", "detail": "x"},
                   {"state": "incomplete", "reason": PRIVATE}, {"state": "incomplete", "reason": "Access is denied"},
                   {"state": "not_ready"}, {"state": "not_ready", "status": "receiver_unavailable"},
                   {"state": "ready", "status": "requires_activation"},
                   {"state": "incomplete", "reason": "private_account_name"},
                   {"state": "not_ready", "status": "requires_activation", "next_action": PRIVATE},
                   {"state": "not_ready", "status": "requires_activation", "error_code": "not upper"},
                   {"state": "not_ready", "status": "requires_activation", "next_action": "x" * 501})
        for answer in invalid:
            with self.subTest(answer), patch("src.adapters.dsh.readiness", return_value=answer):
                with self.assertRaisesRegex(ValueError, "invalid readiness answer") as raised:
                    sessions.readiness(self.root, "dsh", SESSION)
                self.assertNotIn(PRIVATE, str(raised.exception))

    def test_dsh_hook_keeps_the_binding_view_and_tolerates_minimal_answers(self):
        from src.adapters import dsh
        missing = {"bound": False, "session": "session-" + SESSION, "error_code": "DSH_SESSION_NOT_BOUND",
                   "binding_state": "unlisted_in_live_receiver", "next_action": "Run the installer."}
        cases = [({"bound": True}, {"state": "ready"}),
                 ({"bound": True, "binding_state": "host_checks_exact_active_original"},
                  {"state": "ready", "resolution": "host_checks_on_delivery"}),
                 ({"bound": False}, {"state": "not_ready", "status": "requires_receiver_binding"}),
                 (missing, {"state": "not_ready", "status": "requires_receiver_binding",
                            "error_code": "DSH_SESSION_NOT_BOUND", "next_action": "Run the installer."})]
        for binding, expected in cases:
            with self.subTest(binding), patch("src.adapters.dsh.receiver_binding", return_value=binding) as probe:
                self.assertEqual(dsh.readiness(self.root, SESSION), expected)
                probe.assert_called_once_with(self.root, SESSION)
        for error, expected in ((dsh.AmbiguousBinding(PRIVATE), {"state": "ambiguous", "reason": "ambiguous_live_binding"}),
                                (dsh.BindingLimit(PRIVATE), {"state": "incomplete", "reason": "binding_limit_reached"})):
            with self.subTest(error), patch("src.adapters.dsh.receiver_binding", side_effect=error):
                self.assertEqual(dsh.readiness(self.root, SESSION), expected)

    def test_dsh_hook_without_a_live_receiver_reports_the_existing_error_code(self):
        from src.adapters import dsh
        found = dsh.readiness(self.root, SESSION)
        self.assertEqual(found["state"], "not_ready")
        self.assertEqual(found["error_code"], "DSH_RECEIVER_NOT_LOADED")
        self.assertNotIn("--session", found["next_action"])

    def test_dsh_hook_parses_bridge_tokens_in_memory_but_never_returns_them(self):
        from src.adapters import dsh
        token = "ab" * 32
        for profile in ("first", "second"):
            directory = self.root / "state" / "dsh" / profile
            directory.mkdir(parents=True)
            (directory / "binding.json").write_text(json.dumps({
                "protocol": 1, "backend": "dsh_same_host_plugin", "profile": profile, "token": token,
                "pid": 4242, "sessions": ["session-" + SESSION]}), encoding="utf-8")
        with patch("src.adapters.dsh._host_alive", return_value=True):
            found = dsh.readiness(self.root, SESSION)
            mapped = sessions.readiness(self.root, "dsh", SESSION)
        self.assertEqual(found, {"state": "ambiguous", "reason": "ambiguous_live_binding"})
        self.assertEqual(mapped, found)
        self.assertNotIn(token, json.dumps(found))
        self.assertNotIn(str(self.root), json.dumps(found))

    def test_claude_hook_maps_each_resolution_and_never_resolves_as_the_delivering_process(self):
        from src.adapters import claude
        base = {"source": "address", "home": None, "registration": None, "unverified_live": 0}
        cases = [({**base, "home": self.root, "registration": {"session": SESSION}, "reason": None}, {"state": "ready"}),
                 ({**base, "source": "receiver_environment", "reason": "receiver_root_unverified"},
                  {"state": "incomplete", "reason": "receiver_root_unverified"}),
                 ({**base, "reason": "discovery_incomplete"}, {"state": "incomplete", "reason": "discovery_incomplete"}),
                 ({**base, "reason": "ambiguous_live_registration"},
                  {"state": "ambiguous", "reason": "ambiguous_live_registration"}),
                 ({**base, "reason": "ambiguous_original_trace"}, {"state": "ambiguous", "reason": "ambiguous_original_trace"}),
                 ({**base, "reason": "no_live_registration", "unverified_live": 1},
                  {"state": "not_ready", "status": "binding_unverified", "reason": "live_registration_unverified_version"}),
                 ({**base, "home": self.root, "reason": "session_offline"},
                  {"state": "not_ready", "status": "requires_activation", "reason": "session_offline"}),
                 ({**base, "reason": "no_live_registration"},
                  {"state": "not_ready", "status": "requires_activation", "reason": "no_live_registration"})]
        for resolved, expected in cases:
            with self.subTest(expected), patch("src.adapters.claude.effective_root", return_value=resolved) as resolve, \
                    patch("src.adapters.claude._peer_token", side_effect=AssertionError("peer key read")):
                self.assertEqual(claude.readiness(self.root, SESSION, "C:/profile/.claude"), expected)
                resolve.assert_called_once_with(SESSION, "C:/profile/.claude", in_delivery_process=False)
        with patch("src.adapters.claude.effective_root") as resolve:
            with self.assertRaises(ValueError):
                claude.readiness(self.root, "../" + SESSION)
            resolve.assert_not_called()


class ClaudeEffectiveRootTests(unittest.TestCase):
    """The hook, delivery and the wake retry resolve the receiving root with one function."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _isolate_environment(self)
        # Default discovery reads USERPROFILE and LOCALAPPDATA: keep it inside the temporary root.
        os.environ["LOCALAPPDATA"] = str(self.root / "local")
        self.enterContext(patch("pathlib.Path.home", return_value=self.root / "home"))
        config = {"device": "orchard", "peers": {"mill": {"mail_transport": "relay"}}}
        (self.root / "config.json").write_text(json.dumps(config), encoding="utf-8")
        self.endpoint = {"device": "orchard", "client": "claude", "session": SESSION}

    def _synthetic(self, *parts, **options):
        synthetic = SyntheticClaude(self.root.joinpath(*parts), **options)
        self.enterContext(patch("src.adapters.claude._process", side_effect=synthetic.process))
        return synthetic

    def test_counterexample_registration_only_in_another_configured_root_is_not_reported_offline(self):
        from src.adapters import claude
        from src.cli.main import _return_readiness
        configured = self._synthetic("configured", ".claude").home
        for variable in ("XDEV_CLAUDE_HOME", "CLAUDE_CONFIG_DIR"):
            with self.subTest(variable), patch.dict(os.environ, {variable: str(configured)}):
                # Delivery in a process that has this root finds the registration.
                delivered = claude.effective_root(SESSION, in_delivery_process=True)
                self.assertEqual((delivered["source"], delivered["home"]), ("receiver_environment", configured))
                self.assertIsNotNone(delivered["registration"])
                # G1 asked the default homes only and called this offline.
                self.assertEqual(claude._select_home(None, SESSION)[2], "no_live_registration")
                with patch("src.adapters.claude._scan", side_effect=AssertionError("scanned the sender's view")):
                    self.assertEqual(claude.readiness(self.root, SESSION),
                                     {"state": "incomplete", "reason": "receiver_root_unverified"})
                    self.assertEqual(_return_readiness(self.root, self.endpoint),
                                     {"return_address_known": True, "bidirectional_ready": None,
                                      "return_session_status": "binding_unverified",
                                      "return_diagnostic": "receiver_root_unverified"})

    def test_sender_environment_never_stands_in_for_the_receivers(self):
        from src.adapters import claude
        empty = self.root / "empty" / ".claude"
        empty.mkdir(parents=True)
        for environment in ({}, {"XDEV_CLAUDE_HOME": str(empty)}, {"CLAUDE_CONFIG_DIR": str(empty)}):
            with self.subTest(environment), patch.dict(os.environ, environment):
                self.assertEqual(claude.readiness(self.root, SESSION),
                                 {"state": "incomplete", "reason": "receiver_root_unverified"})
        # A live registration visible to the sender does not prove the receiver's root either.
        visible = self._synthetic("visible", ".claude").home
        with patch.dict(os.environ, {"XDEV_CLAUDE_HOME": str(visible)}):
            self.assertEqual(claude.readiness(self.root, SESSION)["reason"], "receiver_root_unverified")

    def test_an_address_root_is_reproducible_and_matches_delivery(self):
        from src.adapters import claude
        configured = self._synthetic("configured", ".claude").home
        addressed = self.root / "addressed" / ".claude"
        with patch.dict(os.environ, {"XDEV_CLAUDE_HOME": str(configured)}):
            delivered = claude.effective_root(SESSION, str(addressed), in_delivery_process=True)
            self.assertEqual((delivered["source"], delivered["registration"]), ("address", None))
            self.assertEqual(claude.readiness(self.root, SESSION, str(addressed)),
                             {"state": "not_ready", "status": "requires_activation", "reason": "no_live_registration"})
            self.assertIsNotNone(claude.effective_root(SESSION, str(configured), in_delivery_process=True)["registration"])
            self.assertEqual(claude.readiness(self.root, SESSION, str(configured)), {"state": "ready"})

    def test_live_registration_of_an_unverified_version_is_listed_separately(self):
        from src.adapters import claude
        expected = {"state": "not_ready", "status": "binding_unverified", "reason": "live_registration_unverified_version"}
        for options in ({"version": "2.1.331", "image_version": "2.1.331"}, {"image_version": "2.1.331"}):
            with self.subTest(options):
                home = self.root / options["image_version"] / str(len(options)) / ".claude"
                synthetic = SyntheticClaude(home, **options)
                (home / "projects" / "session").mkdir(parents=True)
                (home / "projects" / "session" / (SESSION + ".jsonl")).write_text("{}\n", encoding="utf-8")
                with patch("src.adapters.claude._process", side_effect=synthetic.process):
                    self.assertEqual(claude.readiness(self.root, SESSION, str(home)), expected)
                    # Delivery keeps its pinned gate and its existing result for this address.
                    delivered = claude.effective_root(SESSION, str(home), in_delivery_process=True)
                    self.assertEqual((delivered["registration"], delivered["reason"], delivered["unverified_live"]),
                                     (None, "session_offline", 1))
        stale = SyntheticClaude(self.root / "stale" / ".claude", version="2.1.331", alive=False)
        with patch("src.adapters.claude._process", side_effect=stale.process):
            self.assertEqual(claude.readiness(self.root, SESSION, str(stale.home))["reason"], "no_live_registration")

    def test_submit_hook_and_wake_retry_call_the_same_resolution(self):
        from src.adapters import claude
        from src.runtime import wake_recovery
        real = claude.effective_root
        stored = {"status": "received", "message": {"id": "letter-1", "from": "mill", "text": "Hello"}}
        with patch("src.adapters.claude.effective_root", side_effect=real) as resolve, \
                patch("src.runtime.messages.handle", return_value=stored):
            claude.readiness(self.root, SESSION)
            wake_recovery._ready(self.root, {"client": "claude", "session": SESSION})
            claude._submit_legacy(self.root, "letter-1", SESSION)
        self.assertEqual([call.kwargs["in_delivery_process"] for call in resolve.call_args_list], [False, True, True])

    def test_submit_root_precedence_is_unchanged(self):
        from src.adapters import claude
        stored = {"status": "received", "message": {"id": "letter-1", "from": "mill", "text": "Hello"}}
        address, xdev, config = (str(self.root / name / ".claude") for name in ("address", "xdev", "config"))
        cases = [({"XDEV_CLAUDE_HOME": xdev, "CLAUDE_CONFIG_DIR": config}, address, address),
                 ({"XDEV_CLAUDE_HOME": xdev, "CLAUDE_CONFIG_DIR": config}, None, xdev),
                 ({"CLAUDE_CONFIG_DIR": config}, None, config),
                 ({}, None, None)]
        for environment, claude_home, override in cases:
            with self.subTest(environment=environment, claude_home=claude_home), patch.dict(os.environ, environment), \
                    patch("src.runtime.messages.handle", return_value=stored), \
                    patch("src.adapters.claude._select_home", return_value=(None, None, "no_live_registration", 0)) as select:
                result = claude._submit_legacy(self.root, "letter-" + str(len(environment)) + str(bool(claude_home)),
                                               SESSION, claude_home=claude_home)
                select.assert_called_once_with(override, SESSION)
                self.assertEqual((result["status"], result["diagnostic_code"]), ("requires_activation", "no_live_registration"))
        # Without an override, a letter already reserved under a home keeps that home and is not rescanned.
        pinned = str(self.root / "pinned" / ".claude")
        with closing_admissions(claude, self.root) as db, db:
            db.execute("INSERT INTO admissions(session,message_id,home,notice_id) VALUES(?,?,?,?)",
                       (SESSION, "letter-pinned", pinned, "wake-xdev-test"))
        with patch("src.runtime.messages.handle", return_value=stored), \
                patch("src.adapters.claude._select_home") as select, \
                patch("src.adapters.claude._trace_marker", return_value=None) as marker:
            result = claude._submit_legacy(self.root, "letter-pinned", SESSION)
        select.assert_not_called()
        self.assertEqual(marker.call_args.args[0], Path(pinned))
        self.assertEqual(result["status"], "unknown")
        self.assertNotIn("claude_home", result)
        with closing_admissions(claude, self.root) as db:
            saved, = db.execute("SELECT home FROM admissions WHERE session=? AND message_id=?",
                                (SESSION, "letter-pinned")).fetchone()
        self.assertEqual(saved, pinned)

    def test_wake_retry_checks_the_root_its_own_delivery_uses(self):
        from src.adapters import claude
        from src.runtime import wake_recovery
        configured = self._synthetic("configured", ".claude").home
        notice = {"client": "claude", "session": SESSION}
        self.assertFalse(wake_recovery._ready(self.root, notice))
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(configured)}):
            self.assertIsNone(claude._select_home(None, SESSION)[1])  # The address-only view G1 kept.
            self.assertTrue(wake_recovery._ready(self.root, notice))
            self.assertFalse(wake_recovery._ready(self.root, {**notice, "claude_home": str(self.root / "other")}))


def closing_admissions(claude, root):
    from contextlib import closing
    return closing(claude._admissions(root))


class ReturnReadinessMappingTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _isolate_environment(self)
        config = {"device": "orchard", "peers": {"mill": {"mail_transport": "relay"}}}
        (self.root / "config.json").write_text(json.dumps(config), encoding="utf-8")
        self.endpoint = {"device": "orchard", "client": "codex", "session": SESSION}

    def test_hook_states_map_to_public_fields_without_naming_a_client(self):
        from src.cli.main import _RETURN_INBOX_ONLY, _return_readiness
        base = {"return_address_known": True, "bidirectional_ready": None}
        detailed = {"state": "not_ready", "status": "requires_activation", "reason": "session_offline",
                    "error_code": "EXAMPLE_CODE", "next_action": "Open the chat."}
        cases = [(UNKNOWN, {**base, "return_session_status": "address_only"}),
                 ({"state": "ready"}, {**base, "return_session_status": "receiver_registered"}),
                 ({"state": "ready", "resolution": "host_checks_on_delivery"},
                  {**base, "return_session_status": "host_resolves_on_delivery"}),
                 (detailed, {**base, "bidirectional_ready": False, "return_session_status": "requires_activation",
                             "return_error_code": "EXAMPLE_CODE", "return_diagnostic": "session_offline",
                             "return_next_action": "Open the chat."}),
                 ({"state": "not_ready", "status": "binding_unverified", "reason": "live_registration_unverified_version"},
                  {**base, "return_session_status": "binding_unverified",
                   "return_diagnostic": "live_registration_unverified_version", "return_next_action": _RETURN_INBOX_ONLY}),
                 ({"state": "not_ready", "status": "requires_activation"},
                  {**base, "bidirectional_ready": False, "return_session_status": "requires_activation",
                   "return_next_action": _RETURN_INBOX_ONLY}),
                 ({"state": "ambiguous", "reason": "two_live_hosts"},
                  {**base, "return_session_status": "binding_unverified", "return_diagnostic": "two_live_hosts"}),
                 ({"state": "incomplete"},
                  {**base, "return_session_status": "binding_unverified", "return_diagnostic": "incomplete"})]
        public_details = {"error_code": ("EXAMPLE_CODE",), "next_action": ("Open the chat.",),
                          "resolution": ("host_checks_on_delivery",),
                          "reason": ("no_read_only_probe", "two_live_hosts", "session_offline",
                                     "live_registration_unverified_version")}
        for probe, expected in cases:
            with self.subTest(probe), patch("src.adapters.codex.readiness", return_value=probe, create=True), \
                    patch("src.adapters.codex.READINESS_DETAILS", public_details, create=True):
                self.assertEqual(_return_readiness(self.root, self.endpoint), expected)
        # 1.1.2 meaning, kept for older readers: binding_unverified always comes with bidirectional_ready null.
        self.assertTrue(all(expected["bidirectional_ready"] is None for _, expected in cases
                            if expected["return_session_status"] == "binding_unverified"))
        self.assertIn("--wait-reply", _RETURN_INBOX_ONLY)
        self.assertIn("msg wait --reply-to", _RETURN_INBOX_ONLY)

    def test_only_the_descriptor_profile_field_reaches_the_hook(self):
        from src.cli.main import _return_readiness
        home = str(self.root / "codex-home")
        with patch("src.adapters.sessions.readiness", return_value=UNKNOWN) as hook:
            _return_readiness(self.root, {**self.endpoint, "codex_home": home})
            _return_readiness(self.root, {**self.endpoint, "client": "opencode", "session": "ses_x", "codex_home": home})
        self.assertEqual(hook.call_args_list[0].args, (self.root, "codex", SESSION, home))
        self.assertEqual(hook.call_args_list[1].args, (self.root, "opencode", "ses_x", None))

    def test_counterexample_failed_probe_reports_a_code_never_the_exception_text(self):
        from src.cli.main import _return_readiness
        failures = ((OSError(13, "Access is denied", PRIVATE), "probe_io_error"),
                    (PermissionError(13, "Access is denied", PRIVATE), "probe_io_error"),
                    (ValueError("Cannot read " + PRIVATE), "probe_invalid"),
                    (RuntimeError(PRIVATE), "probe_error"), (KeyError(PRIVATE), "probe_error"))
        for error, code in failures:
            with self.subTest(error), patch("src.adapters.sessions.readiness", side_effect=error):
                actual = _return_readiness(self.root, self.endpoint)
            self.assertEqual(actual, {"return_address_known": True, "bidirectional_ready": None,
                                      "return_session_status": "binding_unverified", "return_diagnostic": code})
            self.assertNotIn("Access is denied", json.dumps(actual))
            self.assertNotIn("someone", json.dumps(actual))

    def test_counterexample_adapter_failures_with_local_paths_stay_inside(self):
        from src.cli.main import _return_readiness
        claude = {**self.endpoint, "client": "claude", "claude_home": str(self.root / "profile" / ".claude")}
        dsh = {**self.endpoint, "client": "dsh", "session": "session-" + SESSION}
        cases = [(claude, "src.adapters.claude._select_home", OSError(5, "Access is denied", PRIVATE), "probe_io_error"),
                 (claude, "src.adapters.claude._scan", OSError(5, "Access is denied", PRIVATE), "discovery_incomplete"),
                 (dsh, "src.adapters.dsh.receiver_binding", OSError(5, "Access is denied", PRIVATE), "probe_io_error"),
                 (dsh, "src.adapters.dsh.receiver_binding", ValueError(PRIVATE), "probe_invalid"),
                 (dsh, "src.adapters.dsh.readiness", {"state": "incomplete", "reason": PRIVATE}, "probe_invalid")]
        for endpoint, target, failure, code in cases:
            options = {"return_value": failure} if isinstance(failure, dict) else {"side_effect": failure}
            with self.subTest(target=target, failure=failure), patch(target, **options):
                actual = _return_readiness(self.root, endpoint)
            self.assertNotIn("someone", json.dumps(actual))
            self.assertNotIn("Access is denied", json.dumps(actual))
            self.assertEqual((actual["return_session_status"], actual["return_diagnostic"]), ("binding_unverified", code))

    def test_remote_and_third_party_addresses_do_not_use_the_hook(self):
        from src.cli.main import _return_readiness
        with patch("src.adapters.sessions.readiness") as hook, \
                patch("src.adapters.sessions.receiver_bound", return_value=False):
            remote = _return_readiness(self.root, {**self.endpoint, "device": "mill", "client": "claude"})
            third = _return_readiness(self.root, {"device": "orchard", "client": "example-app", "session": "chat-1"})
        hook.assert_not_called()
        self.assertEqual(remote["return_session_status"], "address_only")
        self.assertEqual(third, {"return_address_known": True, "bidirectional_ready": False,
                                 "return_session_status": "no_host_receiver"})


if __name__ == "__main__":
    unittest.main()
